import {archivedAgencyTriples} from "./agency-suggest.ts";
import {activeFilterIndex, agencyKnownNowhere, agencyListPredicate, agencyMissNote, agencyPredicate, archivedOnSamDate, canonicalDepartment, canonicalSubTier, exactArchivedAgency, type ExactAgency, expandAgencyTerms, ftsQuery, getDataStatus, getOpportunity, notArchivedOnSamClause, NOTICE_TYPES, parentSubTierForOfficeAgency, resolveAgencyTerms, SET_ASIDE_CODES, solicitationMatchSql, solicitationNumberForms, ToolError, type Database, trimChangeHistory} from "./tools.ts";
import {isAuthenticatedMonitor} from "../../shared/edge.ts";
import {easternDate} from "./data-freshness.ts";
import {FEW_MATCHES, keywordSuggestions} from "./keyword-variants.ts";
import {lookupNaics} from "./naics-labels.ts";
import type {Statement} from "./public-types.ts";
import {archiveReachable, HistoryOriginError} from "./remote-sqlite.ts";
import {
  buildAttachmentAllFiles,
  buildAttachmentManifest,
  extractAttachmentFileSlice,
  fetchAttachmentBundle,
  MAX_EXPLORER_SINGLE_FILE_CHARS,
  type AttachmentsBucket,
  type RawAttachmentBundle,
} from "./attachments.ts";

async function runBatch(db: Database, stmts: Statement[]): Promise<{results: Row[]}[]> {
  if (db.batch) return db.batch(stmts) as Promise<{results: Row[]}[]>;
  return Promise.all(stmts.map(s => s.all<Row>()));
}

type Row = Record<string, any>;

const ALLOWED_ORIGIN = /^https:\/\/(www\.)?1102tools\.com$|^https:\/\/[a-z0-9-]+\.1102tools\.pages\.dev$|^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const STATE_RE = /^[A-Za-z]{2}$/;
const NOTICE_ID_RE = /^[0-9a-f]{32}$/i;
const NO_RESPONSE_TYPES = ["Award Notice", "Justification", "Justification and Approval (J&A)"];
export const EXPLORER_FTS = {keepOperatorWords: true, prefixDigitTokens: true};
/** A notice with no response deadline counts as open only if posted within this many days. */
const OPEN_NO_DEADLINE_DAYS = 365;

/** The Explorer's "open only" rule for active notices, shared with the nightly
 *  alerts so a saved "Open Solicitations" alert means what the page showed.
 *  A notice on or past its archive date (US Eastern) is not open: SAM.gov archives
 *  it early that day, though that day's file still lists it. */
export function openOnlyClause(noticeTypes: string[], now: Date): {sql: string; params: unknown[]} {
  const nowUtc = now.toISOString().slice(0, 19) + "Z";
  const recent = new Date(now.getTime() - OPEN_NO_DEADLINE_DAYS * 86400_000).toISOString().slice(0, 10);
  const cut = notArchivedOnSamClause(now);
  const base = `((o.response_deadline_utc IS NULL AND o.posted_date >= ?) OR o.response_deadline_utc >= ?) AND ${cut.sql}`;
  if (noticeTypes.some(t => NO_RESPONSE_TYPES.includes(t))) {
    return {sql: base, params: [recent, nowUtc, ...cut.params]};
  }
  return {
    sql: `${base} AND o.notice_type NOT IN (${NO_RESPONSE_TYPES.map(() => "?").join(", ")})`,
    params: [recent, nowUtc, ...cut.params, ...NO_RESPONSE_TYPES],
  };
}

/** Marks an active-table row on or past its archive date (US Eastern) as archived for display:
 *  SAM.gov has most likely archived it already, though the latest daily file still lists it. */
function markArchivedOnSam<T extends Row>(row: T, now: Date): T {
  if (row._archived || row.archived) return row;
  const date = archivedOnSamDate(row, now);
  return date ? {...row, _archived: true, archived_on: date} : row;
}

export function explorerCorsHeaders(request: Request): Record<string, string> {
  const origin = request.headers.get("Origin");
  const headers: Record<string, string> = {
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Vary": "Origin",
    "X-Content-Type-Options": "nosniff",
  };
  if (origin && ALLOWED_ORIGIN.test(origin)) {
    headers["Access-Control-Allow-Origin"] = origin;
  }
  return headers;
}

function jsonResponse(body: unknown, request: Request, status = 200, extraHeaders: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...explorerCorsHeaders(request),
      ...extraHeaders,
    },
  });
}

function parseList(raw: string | null, fieldName: string, allowed?: string[], pattern?: RegExp, hint?: string): string[] {
  if (!raw || !raw.trim()) return [];
  const items = raw.split(",").map(s => s.trim()).filter(Boolean);
  if (items.length > 20) throw new ToolError(`${fieldName} accepts at most 20 values.`);
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of items) {
    let val: string;
    if (allowed) {
      const hit = allowed.find(a => a.toLowerCase() === item.toLowerCase());
      if (!hit) throw new ToolError(`${fieldName}: ${JSON.stringify(item)} is not a valid ${hint ?? fieldName}.`);
      val = hit;
    } else if (pattern) {
      if (!pattern.test(item)) throw new ToolError(`${fieldName}: ${JSON.stringify(item)} is not ${hint ?? "valid"}.`);
      val = item.toUpperCase();
    } else {
      val = item.toUpperCase();
    }
    if (!seen.has(val)) {
      seen.add(val);
      out.push(val);
    }
  }
  return out;
}

function parseDateParam(raw: string | null, fieldName: string): string | undefined {
  const val = raw?.trim();
  if (!val) return undefined;
  const parsed = new Date(val + "T00:00:00Z");
  if (!DATE_RE.test(val) || Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== val) {
    throw new ToolError(`${fieldName} must be a real date in YYYY-MM-DD form.`);
  }
  return val;
}

function parseStateParam(raw: string | null, fieldName: string): string | undefined {
  const val = raw?.trim();
  if (!val) return undefined;
  if (!STATE_RE.test(val)) throw new ToolError(`${fieldName} must be a 2-letter state code.`);
  return val.toUpperCase();
}

/** One state code or a comma list ("VA, TX"): any of them matches. Returned as sorted
 *  codes joined by commas, so the same states always give the same filter. */
function parseStateListParam(raw: string | null, fieldName: string): string | undefined {
  const val = raw?.trim();
  if (!val) return undefined;
  const codes = [...new Set(val.split(",").map(c => c.trim()).filter(Boolean))];
  if (!codes.length) return undefined;
  if (codes.length > 10) throw new ToolError(`${fieldName} takes at most 10 state codes.`);
  for (const c of codes) {
    if (!STATE_RE.test(c)) throw new ToolError(`${fieldName} must be 2-letter state codes, separated by commas.`);
  }
  return codes.map(c => c.toUpperCase()).sort().join(",");
}

function parseIntParam(raw: string | null, fieldName: string, fallback: number, min: number, max: number): number {
  const val = raw?.trim();
  if (val === undefined || val === "") return fallback;
  if (!/^\d+$/.test(val)) throw new ToolError(`${fieldName} must be a whole number from ${min} to ${max}.`);
  const n = Number(val);
  if (!Number.isSafeInteger(n) || n < min || n > max) {
    throw new ToolError(`${fieldName} must be a whole number from ${min} to ${max}.`);
  }
  return n;
}

const SET_ASIDE_WITH_UNSPEC = [...SET_ASIDE_CODES, "(Unspecified)"];
const SOL_TOKEN_RE = /^[A-Za-z0-9][A-Za-z0-9/_.-]{2,63}$/;
const MAX_SEARCH_WINDOW = 5000;

export interface FilterInput {
  scope: "both" | "active" | "archived";
  keywords?: string;
  notice_types: string[];
  naics_codes: string[];
  psc_codes: string[];
  set_aside_codes: string[];
  agency?: string;
  /** The agencies `agency` names (see resolveAgencyTerms); set by resolveFilterAgency. */
  agency_terms?: string[];
  /** Set by resolveFilterAgency when no current or archived agency name has the agency text: nothing to scan. */
  agency_nowhere?: boolean;
  /** The agency text as the archive's own names, so archive queries seek an index instead of reading every notice. */
  agency_exact?: ExactAgency;
  /** One state code, or several joined by commas (any of them). */
  office_state?: string;
  place_of_performance_state?: string;
  posted_from?: string;
  posted_to?: string;
  deadline_from?: string;
  deadline_to?: string;
  open_only: boolean;
  closed_only: boolean;
}

function parseFilters(sp: URLSearchParams): FilterInput {
  const rawScopeParam = sp.get("scope")?.trim();
  const rawScope = (rawScopeParam && rawScopeParam !== "" ? rawScopeParam : "both").toLowerCase();
  if (rawScope !== "both" && rawScope !== "active" && rawScope !== "archived") {
    throw new ToolError('scope must be "both", "active", or "archived".');
  }
  const scope: "both" | "active" | "archived" = rawScope;
  const keywords = (sp.get("keywords") ?? "").trim().slice(0, 300) || undefined;
  const agency = (sp.get("agency") ?? "").trim().slice(0, 200) || undefined;
  const posted_from = parseDateParam(sp.get("posted_from"), "posted_from");
  const posted_to = parseDateParam(sp.get("posted_to"), "posted_to");
  const deadline_from = parseDateParam(sp.get("deadline_from"), "deadline_from");
  const deadline_to = parseDateParam(sp.get("deadline_to"), "deadline_to");
  if (posted_from && posted_to && posted_from > posted_to) {
    throw new ToolError("posted_from must be on or before posted_to.");
  }
  if (deadline_from && deadline_to && deadline_from > deadline_to) {
    throw new ToolError("deadline_from must be on or before deadline_to.");
  }
  const rawOpen = sp.get("open_only")?.trim();
  if (rawOpen && rawOpen !== "true" && rawOpen !== "false") throw new ToolError("open_only must be true or false.");
  const rawClosed = sp.get("closed_only")?.trim();
  if (rawClosed && rawClosed !== "true" && rawClosed !== "false") throw new ToolError("closed_only must be true or false.");
  return {
    scope,
    keywords,
    notice_types: parseList(sp.get("notice_types"), "notice_types", NOTICE_TYPES, undefined, "SAM.gov notice type"),
    naics_codes: parseList(sp.get("naics_codes"), "naics_codes", undefined, /^\d{2,6}$/, "a 2- to 6-digit NAICS code"),
    psc_codes: parseList(sp.get("psc_codes"), "psc_codes", undefined, /^[A-Z0-9]{1,4}$/i, "a PSC code or prefix of up to 4 characters"),
    set_aside_codes: parseList(sp.get("set_aside_codes"), "set_aside_codes", SET_ASIDE_WITH_UNSPEC, undefined, "SAM.gov set-aside code"),
    agency,
    office_state: parseStateListParam(sp.get("office_state"), "office_state"),
    place_of_performance_state: parseStateParam(sp.get("place_of_performance_state"), "place_of_performance_state"),
    posted_from,
    posted_to,
    deadline_from,
    deadline_to,
    open_only: rawOpen === "true",
    closed_only: rawClosed === "true",
  };
}

interface SqlParts {
  from: string;
  whereSql: string;
  params: unknown[];
  fts: boolean;
  solCandidate?: string;
  isNoticeId?: boolean;
  emptyMatch?: boolean;
  /** Active table only: the filter index to seek instead of scanning opp_facets. */
  activeIndex?: string | null;
}

/** Fills in agency_terms, so "Army, Navy" searches both agencies. */
async function resolveFilterAgency(db: Database, f: FilterInput, historyDbs: Database[] = []): Promise<FilterInput> {
  f.agency_terms = await resolveAgencyTerms(db, f.agency);
  // Long agency text no notice has took ~7 s over Live and Archived to answer zero; it is answered at once instead.
  if (f.agency && f.agency_terms.length) {
    const shards = f.scope === "active" ? [] : historyDbs;
    f.agency_nowhere = await agencyKnownNowhere(db, f.agency_terms, shards);
    const text = f.agency_terms[0];
    // % and _ are wildcards in the Explorer's agency text, which exact names cannot follow.
    if (shards.length && !f.agency_nowhere && f.agency_terms.length === 1 && !/[%_]/.test(text)
      && !canonicalDepartment(f.agency) && !canonicalSubTier(f.agency) && !parentSubTierForOfficeAgency(f.agency)) {
      try {
        const triples = (await Promise.all(shards.map((h, i) => archivedAgencyTriples(h, i)))).flat();
        f.agency_exact = exactArchivedAgency(text, triples);
      } catch { /* the names could not be read: match the text as before */ }
    }
  }
  return f;
}

function ridFacetFromSql(q: SqlParts, _f: FilterInput, archivedTable: boolean): string | null {
  const table = archivedTable ? "archived_opportunities" : "opportunities";
  const ftsTable = archivedTable ? "archived_opportunities_fts" : "opportunities_fts";
  const idx = archivedTable ? "arch_rid_facets" : "opp_rid_facets";
  if (q.fts) return `${ftsTable} JOIN ${table} o INDEXED BY ${idx} ON o.rowid = ${ftsTable}.rowid`;
  if (q.solCandidate) return `${table} o INDEXED BY ${idx}`;
  return null;
}

function facetFromSql(q: SqlParts, f: FilterInput, archivedTable: boolean): string {
  if (q.isNoticeId) return q.from;
  if (q.fts || q.solCandidate) return ridFacetFromSql(q, f, archivedTable) ?? q.from;
  if (archivedTable && (f.deadline_from || f.deadline_to)) {
    return "archived_opportunities o INDEXED BY arch_deadline_posted";
  }
  if (!archivedTable) return `opportunities o INDEXED BY ${q.activeIndex ?? "opp_facets"}`;
  if (canonicalDepartment(f.agency)) {
    return "archived_opportunities o INDEXED BY arch_dept_posted";
  }
  if (canonicalSubTier(f.agency) || parentSubTierForOfficeAgency(f.agency)) {
    return "archived_opportunities o INDEXED BY arch_subtier_posted";
  }
  if (f.agency_exact) return `archived_opportunities o INDEXED BY ${f.agency_exact.index}`;
  if (!f.agency) {
    if (f.office_state) return "archived_opportunities o INDEXED BY arch_state_posted";
    if (f.place_of_performance_state) return "archived_opportunities o INDEXED BY arch_pop_state_posted";
    if (f.psc_codes.length) return "archived_opportunities o INDEXED BY arch_psc_posted";
    if (f.naics_codes.length) return "archived_opportunities o INDEXED BY arch_naics_posted";
    if (f.set_aside_codes.length) return "archived_opportunities o INDEXED BY arch_set_aside_posted";
    if (f.notice_types.length) return "archived_opportunities o INDEXED BY arch_type_posted";
    if (f.posted_from || f.posted_to) return "archived_opportunities o INDEXED BY arch_posted_facets";
  }
  return "archived_opportunities o INDEXED BY arch_facets";
}

function sortedRowScanFromSql(q: SqlParts, f: FilterInput, archivedTable: boolean): string {
  if (!archivedTable || q.fts || q.solCandidate || q.isNoticeId) return q.from;
  if (f.deadline_from || f.deadline_to) return "archived_opportunities o INDEXED BY arch_deadline_posted";
  if (canonicalDepartment(f.agency)) return "archived_opportunities o INDEXED BY arch_dept_posted";
  if (canonicalSubTier(f.agency) || parentSubTierForOfficeAgency(f.agency)) return "archived_opportunities o INDEXED BY arch_subtier_posted";
  if (f.agency) return q.from;
  if (f.office_state) return "archived_opportunities o INDEXED BY arch_state_posted";
  if (f.place_of_performance_state) return "archived_opportunities o INDEXED BY arch_pop_state_posted";
  if (f.psc_codes.length) return "archived_opportunities o INDEXED BY arch_psc_posted";
  if (f.naics_codes.length === 1 && f.naics_codes[0].length === 6) return "archived_opportunities o INDEXED BY arch_naics_posted";
  if (f.set_aside_codes.length === 1 && f.set_aside_codes[0] !== "(Unspecified)") return "archived_opportunities o INDEXED BY arch_set_aside_posted";
  if (f.notice_types.length === 1) return "archived_opportunities o INDEXED BY arch_type_posted";
  if (f.posted_from || f.posted_to || (!f.naics_codes.length && !f.set_aside_codes.length && !f.notice_types.length)) {
    return "archived_opportunities o INDEXED BY arch_posted_facets";
  }
  return q.from;
}

/** archiveDay (active table only): the notices on or past their archive date (US Eastern). SAM.gov has archived them
 *  though its latest file still lists them, so they count as archived; every other active-table query leaves them out. */
function buildSql(f: FilterInput, now: Date, archivedTable: boolean, archiveDay = false): SqlParts {
  const table = archivedTable ? "archived_opportunities" : "opportunities";
  const ftsTable = archivedTable ? "archived_opportunities_fts" : "opportunities_fts";
  let from = `${table} o`;
  const where: string[] = ["o.is_latest = 1"];
  const params: unknown[] = [];
  let fts = false;
  let solCandidate: string | undefined;
  let isNoticeId = false;
  let emptyMatch = false;

  if (f.keywords) {
    const kw = f.keywords.trim();
    if (NOTICE_ID_RE.test(kw)) {
      // Exact 32-hex Notice ID lookup (matches even if superseded by a later amendment)
      where[0] = "o.notice_id = ?";
      params.push(kw.toLowerCase());
      isNoticeId = true;
    } else if (SOL_TOKEN_RE.test(kw) && /\d/.test(kw)) {
      // Single alphanumeric/code token containing digits (e.g. N0016427Q0003, 0GA2191, W912J3-21-Q-0005, F-35):
      // union indexed solicitation_number lookup with FTS5 title/description search.
      const match = ftsQuery(kw, EXPLORER_FTS);
      const forms = solicitationNumberForms(kw);
      solCandidate = kw;
      if (match) {
        where.push(
          `o.rowid IN (SELECT rowid FROM ${ftsTable} WHERE ${ftsTable} MATCH ? UNION SELECT rowid FROM ${table} WHERE ${solicitationMatchSql("solicitation_number", forms.length)})`
        );
        params.push(match, ...forms);
      } else {
        where.push(solicitationMatchSql("o.solicitation_number", forms.length));
        params.push(...forms);
      }
    } else {
      const match = ftsQuery(kw, EXPLORER_FTS);
      if (!match) {
        where.push("1 = 0");
        emptyMatch = true;
      } else {
        from = `${ftsTable} JOIN ${table} o ON o.rowid = ${ftsTable}.rowid`;
        where.push(`${ftsTable} MATCH ?`);
        params.push(match);
        fts = true;
      }
    }
  }
  if (f.notice_types.length) {
    where.push(`o.notice_type IN (${f.notice_types.map(() => "?").join(", ")})`);
    params.push(...f.notice_types);
  }
  const addPrefixClauses = (col: string, codes: string[], exactLen: number) => {
    if (!codes.length) return;
    const clauses: string[] = [];
    for (const raw of codes) {
      const c = raw.toUpperCase();
      if (c.length >= exactLen) {
        clauses.push(`${col} = ?`);
        params.push(c);
      } else {
        const upper = c.slice(0, -1) + String.fromCharCode(c.charCodeAt(c.length - 1) + 1);
        clauses.push(`(${col} >= ? AND ${col} < ?)`);
        params.push(c, upper);
      }
    }
    where.push(`(${clauses.join(" OR ")})`);
  };
  addPrefixClauses("o.naics_code", f.naics_codes, 6);
  addPrefixClauses("o.psc_code", f.psc_codes, 4);
  if (f.set_aside_codes.length) {
    const hasUnspec = f.set_aside_codes.includes("(Unspecified)");
    const realCodes = f.set_aside_codes.filter(c => c !== "(Unspecified)");
    if (hasUnspec && realCodes.length) {
      where.push(`(o.set_aside_code IS NULL OR o.set_aside_code = '' OR o.set_aside_code IN (${realCodes.map(() => "?").join(", ")}))`);
      params.push(...realCodes);
    } else if (hasUnspec) {
      where.push("(o.set_aside_code IS NULL OR o.set_aside_code = '')");
    } else {
      where.push(`o.set_aside_code IN (${realCodes.map(() => "?").join(", ")})`);
      params.push(...realCodes);
    }
  }
  const isIndexedAgency = Boolean(canonicalDepartment(f.agency) || canonicalSubTier(f.agency) || parentSubTierForOfficeAgency(f.agency));
  if (f.agency && isIndexedAgency) {
    const ap = agencyPredicate(f.agency);
    where.push(ap.sql);
    params.push(...ap.params);
  }
  if (f.place_of_performance_state) {
    where.push("o.pop_state = ?");
    params.push(f.place_of_performance_state);
  }
  if (f.office_state) {
    const states = f.office_state.split(",");
    where.push(states.length === 1 ? "o.office_state = ?" : `o.office_state IN (${states.map(() => "?").join(", ")})`);
    params.push(...states);
  }
  if (f.posted_from) {
    where.push("o.posted_date >= ?");
    params.push(f.posted_from);
  }
  if (f.posted_to) {
    where.push("o.posted_date <= ?");
    params.push(f.posted_to);
  }
  if (f.deadline_from) {
    where.push("substr(o.response_deadline, 1, 10) >= ?");
    params.push(f.deadline_from);
  }
  if (f.deadline_to) {
    where.push("substr(o.response_deadline, 1, 10) <= ?");
    params.push(f.deadline_to);
  }
  if (f.agency && !isIndexedAgency) {
    if (f.agency_nowhere) {
      where.push("1 = 0");
      emptyMatch = true;
    } else {
      const ap = (archivedTable ? f.agency_exact : undefined) ?? agencyListPredicate(f.agency_terms ?? [f.agency]);
      where.push(ap.sql);
      params.push(...ap.params);
    }
  }
  if (archiveDay) {
    where.push("o.archive_date <= ?");
    params.push(easternDate(now));
    if (f.open_only) emptyMatch = true;
  } else if (!archivedTable && !f.open_only) {
    // Live means what SAM.gov shows as active (the open-only rule below carries the same cutoff).
    const cut = notArchivedOnSamClause(now);
    where.push(cut.sql);
    params.push(...cut.params);
  }
  if (f.open_only) {
    if (archivedTable) {
      where.push("1 = 0");
      emptyMatch = true;
    } else {
      const open = openOnlyClause(f.notice_types, now);
      where.push(open.sql);
      params.push(...open.params);
    }
  }
  if (f.closed_only && !archivedTable) {
    const nowUtc = now.toISOString().slice(0, 19) + "Z";
    where.push("(o.response_deadline_utc IS NOT NULL AND o.response_deadline_utc < ?)");
    params.push(nowUtc);
  }

  const activeIndex = !archivedTable && !fts && !solCandidate && !isNoticeId ? activeFilterIndex(where, canonicalDepartment(f.agency)) : null;
  return {from, whereSql: ` WHERE ${where.join(" AND ")}`, params, fts, solCandidate, isNoticeId, emptyMatch, activeIndex};
}

function mergeFacets(
  activeRows: {value: string | null; count: number}[],
  archivedRows: {value: string | null; count: number}[],
  limit: number,
  sortByKeyDesc = false,
): {value: string; active: number; archived: number; total: number}[] {
  const map = new Map<string, {active: number; archived: number}>();
  for (const r of activeRows) {
    const k = r.value ?? "(Unspecified)";
    const cur = map.get(k) ?? {active: 0, archived: 0};
    cur.active += Number(r.count ?? 0);
    map.set(k, cur);
  }
  for (const r of archivedRows) {
    const k = r.value ?? "(Unspecified)";
    const cur = map.get(k) ?? {active: 0, archived: 0};
    cur.archived += Number(r.count ?? 0);
    map.set(k, cur);
  }
  const items = [...map.entries()].map(([value, c]) => ({
    value,
    active: c.active,
    archived: c.archived,
    total: c.active + c.archived,
  }));
  if (sortByKeyDesc) {
    items.sort((a, b) => b.value.localeCompare(a.value));
    return items.slice(0, limit).reverse();
  }
  items.sort((a, b) => (b.total - a.total) || a.value.localeCompare(b.value));
  return items.slice(0, limit);
}

function isUnfiltered(f: FilterInput): boolean {
  return !f.keywords && !f.notice_types.length && !f.naics_codes.length && !f.psc_codes.length &&
    !f.set_aside_codes.length && !f.agency && !f.office_state && !f.place_of_performance_state &&
    !f.posted_from && !f.posted_to && !f.deadline_from && !f.deadline_to && !f.open_only && !f.closed_only;
}

export interface RollupShape {
  total: number;
  timeline: {value: string | null; count: number}[];
  agency: {value: string | null; count: number}[];
  notice_type: {value: string | null; count: number}[];
  set_aside: {value: string | null; count: number}[];
  naics: {value: string | null; count: number}[];
}

const EMPTY_ROLLUP: RollupShape = {total: 0, timeline: [], agency: [], notice_type: [], set_aside: [], naics: []};

interface ShardDateBounds {
  minDate: string | null;
  maxDate: string | null;
}

const SHARD_ROLLUP_MEM_MAX = 64;
const shardRollupMemCache = new Map<string, {expiresAt: number; value: unknown}>();
let globalHeroMemCache: {key: string; expiresAt: number; value: Row} | null = null;

function setRollupMemCache(key: string, value: unknown, ttlMs = 60_000): void {
  const nowMs = Date.now();
  if (shardRollupMemCache.size >= SHARD_ROLLUP_MEM_MAX && !shardRollupMemCache.has(key)) {
    for (const [k, v] of shardRollupMemCache) {
      if (v.expiresAt <= nowMs) shardRollupMemCache.delete(k);
    }
    while (shardRollupMemCache.size >= SHARD_ROLLUP_MEM_MAX) {
      const oldest = shardRollupMemCache.keys().next().value;
      if (oldest === undefined) break;
      shardRollupMemCache.delete(oldest);
    }
  }
  shardRollupMemCache.set(key, {expiresAt: nowMs + ttlMs, value});
}

const ARCHIVE_DEGRADED_REASON = "6-year historical archive is temporarily unavailable. Showing live SAM.gov notices only.";
const ARCHIVE_ONLY_UNAVAILABLE_ERROR = "SAM.gov 6-year historical archive is temporarily unavailable. Live active notices are still available.";

/** Whether the archive's server answers, kept per isolate: 30 s when it does, 10 s when it does not. Asked when an
 *  answer would describe the archive from figures mirrored in the active database, which stay readable while the
 *  archive itself is down. */
const archiveUpMemo = new WeakMap<object, {until: number; up: boolean}>();
let archiveUpShared: {until: number; up: boolean} | null = null;
async function archiveUp(historyDb: Database, shared: boolean): Promise<boolean> {
  const kept = shared ? archiveUpShared : archiveUpMemo.get(historyDb);
  if (kept && kept.until > Date.now()) return kept.up;
  const up = await archiveReachable(historyDb);
  const memo = {until: Date.now() + (up ? 30_000 : 10_000), up};
  if (shared) archiveUpShared = memo;
  else archiveUpMemo.set(historyDb, memo);
  return up;
}
const archiveDownError = () => new HistoryOriginError("history_origin", "Archive server is unreachable.");

export function archiveRollupSpec(f: FilterInput): {statusKey: string; codes: string[] | null; partialMap?: boolean} | null {
  if (
    f.keywords || f.naics_codes.length || f.psc_codes.length ||
    f.office_state || f.place_of_performance_state || f.posted_from || f.posted_to ||
    f.deadline_from || f.deadline_to || f.open_only
  ) {
    return null;
  }
  if (f.agency) {
    if (f.notice_types.length || f.set_aside_codes.length) return null;
    if ((f.agency_terms?.length ?? 1) > 1) return null;
    const terms = expandAgencyTerms(f.agency);
    if (terms.length !== 1) return null;
    return {statusKey: "explorer_agency_rollups", codes: [terms[0].trim().toUpperCase()], partialMap: true};
  }
  if (!f.notice_types.length && !f.set_aside_codes.length) {
    return {statusKey: "explorer_overview_rollup", codes: null};
  }
  if (f.notice_types.length > 0 && !f.set_aside_codes.length) {
    return {statusKey: "explorer_nt_rollups", codes: f.notice_types};
  }
  if (f.set_aside_codes.length > 0 && !f.notice_types.length) {
    return {statusKey: "explorer_sa_rollups", codes: f.set_aside_codes};
  }
  return null;
}

function combineRollups(parts: RollupShape[]): RollupShape {
  if (parts.length === 0) return EMPTY_ROLLUP;
  if (parts.length === 1) return parts[0];
  const NULL_SENTINEL = "\0__NULL__\0";
  const sumBucket = (key: keyof Omit<RollupShape, "total">, cap?: number) => {
    const m = new Map<string, number>();
    for (const p of parts) {
      for (const r of p[key] ?? []) {
        const k = r.value === null ? NULL_SENTINEL : r.value;
        m.set(k, (m.get(k) ?? 0) + Number(r.count ?? 0));
      }
    }
    const out = [...m.entries()].map(([k, count]) => ({
      value: k === NULL_SENTINEL ? null : k,
      count,
    }));
    if (key === "timeline") {
      out.sort((a, b) => String(b.value ?? "").localeCompare(String(a.value ?? "")));
      return out.slice(0, 80);
    }
    out.sort((a, b) => (b.count - a.count) || String(a.value ?? "").localeCompare(String(b.value ?? "")));
    return cap ? out.slice(0, cap) : out;
  };
  return {
    total: parts.reduce((s, p) => s + Number(p.total ?? 0), 0),
    timeline: sumBucket("timeline"),
    // No cap here: mergeFacets cuts to the top 10 after every database is added in.
    agency: sumBucket("agency"),
    notice_type: sumBucket("notice_type"),
    set_aside: sumBucket("set_aside"),
    naics: sumBucket("naics"),
  };
}

async function readPrecomputedArchiveRollup(
  targetDb: Database,
  shardIdx: number,
  f: FilterInput,
  memStampKey: string | null,
  statusTable: "history_status" | "load_status" = "history_status",
): Promise<RollupShape | null> {
  const spec = archiveRollupSpec(f);
  if (!spec) return null;
  const keyName = statusTable === "load_status" ? `archive_${spec.statusKey}` : spec.statusKey;
  const cacheId = memStampKey ? `rollup:${memStampKey}:${statusTable}:${shardIdx}:${keyName}` : null;
  let parsed: unknown;
  if (cacheId) {
    const hit = shardRollupMemCache.get(cacheId);
    if (hit && hit.expiresAt > Date.now()) parsed = hit.value;
  }
  if (parsed === undefined) {
    const pre = await targetDb.prepare(`SELECT value FROM ${statusTable} WHERE key = ?`)
      .bind(keyName)
      .all<{value: string}>();
    const raw = pre.results?.[0]?.value;
    if (!raw) return null;
    try {
      parsed = JSON.parse(raw);
    } catch {
      return null;
    }
    if (cacheId && parsed && typeof parsed === "object") {
      setRollupMemCache(cacheId, parsed);
    }
  }
  if (!parsed || typeof parsed !== "object") return null;
  if (spec.codes === null) {
    const r = parsed as RollupShape;
    return typeof r.total === "number" && Array.isArray(r.timeline) ? r : null;
  }
  const map = parsed as Record<string, RollupShape>;
  if (spec.partialMap && spec.codes.some(code => !Object.hasOwn(map, code) || !map[code])) {
    return null;
  }
  const slices = spec.codes.map(code => map[code] ?? EMPTY_ROLLUP);
  return combineRollups(slices);
}

async function readMirroredArchiveBounds(
  activeDb: Database,
  memStampKey: string | null,
): Promise<ShardDateBounds[] | null> {
  const cacheId = memStampKey ? `mirrored_bounds:${memStampKey}` : null;
  if (cacheId) {
    const hit = shardRollupMemCache.get(cacheId);
    if (hit && hit.expiresAt > Date.now()) return hit.value as ShardDateBounds[];
  }
  const res = await activeDb.prepare("SELECT value FROM load_status WHERE key = 'archive_history_meta' LIMIT 1")
    .bind().all<{value: string}>().catch(() => ({results: [] as {value: string}[]}));
  const raw = res.results?.[0]?.value;
  if (!raw) return null;
  try {
    const meta = JSON.parse(raw) as {shard_bounds?: ShardDateBounds[]};
    if (Array.isArray(meta.shard_bounds)) {
      if (cacheId) setRollupMemCache(cacheId, meta.shard_bounds);
      return meta.shard_bounds;
    }
  } catch { /* ignore */ }
  return null;
}

async function readMirroredLatestArchiveRows(
  activeDb: Database,
  memStampKey: string | null,
): Promise<Row[] | null> {
  const cacheId = memStampKey ? `mirrored_latest50:${memStampKey}` : null;
  if (cacheId) {
    const hit = shardRollupMemCache.get(cacheId);
    if (hit && hit.expiresAt > Date.now()) return hit.value as Row[];
  }
  const res = await activeDb.prepare("SELECT value FROM load_status WHERE key = 'archive_latest_50_rows' LIMIT 1")
    .bind().all<{value: string}>().catch(() => ({results: [] as {value: string}[]}));
  const raw = res.results?.[0]?.value;
  if (!raw) return null;
  try {
    const rows = JSON.parse(raw) as Row[];
    if (Array.isArray(rows)) {
      const tagged = rows.map(r => ({...r, _archived: true}));
      if (cacheId) setRollupMemCache(cacheId, tagged);
      return tagged;
    }
  } catch { /* ignore */ }
  return null;
}

async function shardMatchesDateRange(
  activeDb: Database,
  targetDb: Database,
  shardIdx: number,
  expectedShards: number,
  postedFrom: string | undefined,
  postedTo: string | undefined,
  memStampKey: string | null,
): Promise<boolean> {
  if (!postedFrom && !postedTo) return true;
  const mirrored = await readMirroredArchiveBounds(activeDb, memStampKey);
  if (mirrored && mirrored.length === expectedShards && mirrored[shardIdx]) {
    const b = mirrored[shardIdx];
    if (postedFrom && b.maxDate && postedFrom > b.maxDate) return false;
    if (postedTo && b.minDate && postedTo < b.minDate) return false;
    return true;
  }
  const cacheId = memStampKey ? `bounds:${memStampKey}:${shardIdx}` : null;
  let bounds: ShardDateBounds | undefined;
  if (cacheId) {
    const hit = shardRollupMemCache.get(cacheId);
    if (hit && hit.expiresAt > Date.now()) bounds = hit.value as ShardDateBounds;
  }
  if (!bounds) {
    const res = await targetDb.prepare(
      "SELECT key, value FROM history_status WHERE key IN ('earliest_posted_date', 'latest_posted_date')"
    ).bind().all<{key: string; value: string}>();
    let minDate: string | null = null;
    let maxDate: string | null = null;
    for (const r of res.results ?? []) {
      let val: unknown = r.value;
      try { val = JSON.parse(r.value); } catch { /* plain string */ }
      if (typeof val === "string" && DATE_RE.test(val)) {
        if (r.key === "earliest_posted_date") minDate = val;
        if (r.key === "latest_posted_date") maxDate = val;
      }
    }
    bounds = {minDate, maxDate};
    if (cacheId) {
      setRollupMemCache(cacheId, bounds);
    }
  }
  if (postedFrom && bounds.maxDate && postedFrom > bounds.maxDate) return false;
  if (postedTo && bounds.minDate && postedTo < bounds.minDate) return false;
  return true;
}

/** Latest notices in the active table on or past their archive date (US Eastern), counted as archived. */
async function countArchiveDay(db: Database, now: Date): Promise<number> {
  const stored = await readActiveOverviewRollup(db, easternDate(now), true);
  if (stored) return stored.total;
  const res = await db.prepare(
    "SELECT COUNT(*) AS n FROM opportunities o INDEXED BY opp_facets WHERE o.is_latest = 1 AND o.archive_date <= ?"
  ).bind(easternDate(now)).all<{n: number}>();
  return Number(res.results?.[0]?.n ?? 0);
}

async function getGlobalHeroStatus(
  db: Database,
  historyDbs: Database[],
  now: Date,
  memStampKey: string | null,
): Promise<Row> {
  const heroKey = memStampKey ? `${memStampKey}@${Math.floor(now.getTime() / 60_000)}` : null;
  if (heroKey && globalHeroMemCache && globalHeroMemCache.key === heroKey && globalHeroMemCache.expiresAt > Date.now()) {
    return globalHeroMemCache.value;
  }
  const nowUtc = now.toISOString().slice(0, 19) + "Z";
  const in14dUtc = new Date(now.getTime() + 14 * 86400_000).toISOString().slice(0, 19) + "Z";
  const [dataStatus, archiveDayTotal, closingSoonRes] = await Promise.all([
    getDataStatus(db, {}, now, historyDbs[0], historyDbs[1]),
    countArchiveDay(db, now),
    db.prepare(
      // opp_deadline seeks the 14-day window (~15K entries) instead of every latest notice (~53K).
      `SELECT COUNT(*) AS n FROM opportunities INDEXED BY opp_deadline
       WHERE is_latest = 1 AND response_deadline_utc >= ? AND response_deadline_utc <= ?
         AND notice_type NOT IN (${NO_RESPONSE_TYPES.map(() => "?").join(", ")})`
    ).bind(nowUtc, in14dUtc, ...NO_RESPONSE_TYPES).all<{n: number}>(),
  ]);
  const ds = dataStatus as Row;
  const mergedHistory: Row | null = ds.history ? {...ds.history} : null;
  if (mergedHistory && Number(mergedHistory.archived_latest_versions) > 0) {
    mergedHistory.archived_latest_versions = Number(mergedHistory.archived_latest_versions) + archiveDayTotal;
  }
  const statusObj = {
    file_date: ds.file_date ?? null,
    loaded_at: ds.loaded_at ?? null,
    active_notices: ds.active_notices ?? 0,
    active_latest_versions: Math.max(0, Number(ds.latest_versions ?? 0) - archiveDayTotal),
    closing_soon_14d: Number(closingSoonRes.results?.[0]?.n ?? 0),
    history: mergedHistory,
  };
  if (heroKey && (historyDbs.length === 0 || mergedHistory !== null)) {
    globalHeroMemCache = {key: heroKey, expiresAt: Date.now() + 60_000, value: statusObj};
  }
  return statusObj;
}

/** base minus each part, bucket by bucket (a value missing from a capped base list was past its cap). */
function subtractRollups(base: RollupShape, parts: RollupShape[]): RollupShape {
  if (!parts.length) return base;
  const NULL_SENTINEL = "\0__NULL__\0";
  const bucket = (key: keyof Omit<RollupShape, "total">) => {
    const m = new Map<string, number>();
    for (const r of base[key] ?? []) m.set(r.value === null ? NULL_SENTINEL : r.value, Number(r.count ?? 0));
    for (const p of parts) {
      for (const r of p[key] ?? []) {
        const k = r.value === null ? NULL_SENTINEL : r.value;
        if (m.has(k)) m.set(k, (m.get(k) ?? 0) - Number(r.count ?? 0));
      }
    }
    const out = [...m.entries()].filter(([, count]) => count > 0).map(([k, count]) => ({value: k === NULL_SENTINEL ? null : k, count}));
    if (key === "timeline") out.sort((a, b) => String(b.value ?? "").localeCompare(String(a.value ?? "")));
    else out.sort((a, b) => (b.count - a.count) || String(a.value ?? "").localeCompare(String(b.value ?? "")));
    return out;
  };
  return {
    total: Math.max(0, Number(base.total ?? 0) - parts.reduce((s, p) => s + Number(p.total ?? 0), 0)),
    timeline: bucket("timeline"),
    agency: bucket("agency"),
    notice_type: bucket("notice_type"),
    set_aside: bucket("set_aside"),
    naics: bucket("naics"),
  };
}

/** The unfiltered active overview rollup the nightly loader stores with each load
 *  (load_status.active_overview_rollup): the same query the landing page would run
 *  over every latest notice (~500K rows read), read as two rows. Used only when it was
 *  computed from the load now in the table (matching source_sha256); else null.
 *
 *  archiveCutoff: the US Eastern date on or before which an archive date
 *  means SAM.gov has archived the notice. The loader stores, per archive date, the
 *  rollup of the latest notices with that date (archive_days, complete through
 *  archive_days_through); those up to the cutoff are taken out, so the counts match
 *  search. archiveDay returns the taken-out notices instead. Without them, or past
 *  the dates they cover, null (live query). */
export async function readActiveOverviewRollup(db: Database, archiveCutoff: string, archiveDay = false): Promise<RollupShape | null> {
  try {
    const row = (await db.prepare(
      "SELECT (SELECT value FROM load_status WHERE key = 'active_overview_rollup') AS r, (SELECT value FROM load_status WHERE key = 'source_sha256') AS s"
    ).bind().all<{r: string | null; s: string | null}>()).results?.[0];
    if (!row?.r || !row.s) return null;
    const stored = JSON.parse(row.r) as {source_sha256?: string; rollup?: RollupShape; archive_days?: Record<string, RollupShape>; archive_days_through?: string};
    if (!stored.rollup || stored.source_sha256 !== JSON.parse(row.s)) return null;
    const through = stored.archive_days_through;
    if (!stored.archive_days || typeof stored.archive_days !== "object" || typeof through !== "string" || !DATE_RE.test(through) || archiveCutoff > through) {
      return null;
    }
    const parts = Object.entries(stored.archive_days).filter(([d]) => d <= archiveCutoff).map(([, r]) => r);
    return archiveDay ? combineRollups(parts) : subtractRollups(stored.rollup, parts);
  } catch {
    return null;
  }
}

/** Handles GET /api/explorer/overview — dual Present vs Historical summary + 72-month timeline + facets. */
async function handleOverview(db: Database, historyDbs: Database[], sp: URLSearchParams, now: Date, memStampKey: string | null = null, checkArchive = true) {
  const f = await resolveFilterAgency(db, parseFilters(sp), historyDbs);
  const wantActive = f.scope === "both" || f.scope === "active";
  const wantArchived = (f.scope === "both" || f.scope === "archived") && historyDbs.length > 0;
  const unfiltered = isUnfiltered(f);
  // Notices on or past their archive date (US Eastern) count as archived, as search shows them.
  const archiveCutoff = easternDate(now);
  const keepTimeline = sp.get("keep_timeline") === "1" && Boolean(f.posted_from || f.posted_to);
  const fTimeline: FilterInput = keepTimeline ? {...f, posted_from: undefined, posted_to: undefined} : f;

  const statusPromise = getGlobalHeroStatus(db, historyDbs, now, memStampKey);

  const runFacetBatch = async (targetDb: Database, archivedTable: boolean, shardIdx = 0, archiveDay = false): Promise<RollupShape> => {
    const activeOverviewKey = memStampKey ? `active_overview:${memStampKey}:${archiveCutoff}:${archiveDay ? "archive_day" : "live"}` : null;
    // Fast path for archive shards: read pre-computed rollup (unfiltered, Notice Type, or Set-Aside) in 1 row instead of scanning up to 860K rows.
    if (archivedTable) {
      const pre = await readPrecomputedArchiveRollup(targetDb, shardIdx, f, memStampKey);
      if (pre) return pre;
    } else if (unfiltered && activeOverviewKey) {
      const hit = shardRollupMemCache.get(activeOverviewKey);
      if (hit && hit.expiresAt > Date.now()) return hit.value as RollupShape;
    }
    if (!archivedTable && unfiltered) {
      const pre = await readActiveOverviewRollup(targetDb, archiveCutoff, archiveDay);
      if (pre) {
        if (activeOverviewKey) setRollupMemCache(activeOverviewKey, pre, 60_000);
        return pre;
      }
    }
    const q = buildSql(f, now, archivedTable, archiveDay);
    if (q.emptyMatch) {
      return EMPTY_ROLLUP;
    }
    let preTimeline: {value: string | null; count: number}[] | null = null;
    if (keepTimeline && archivedTable) {
      const preTl = await readPrecomputedArchiveRollup(targetDb, shardIdx, fTimeline, memStampKey);
      if (preTl) preTimeline = preTl.timeline;
    }
    if (archivedTable && (f.posted_from || f.posted_to)) {
      const inRange = await shardMatchesDateRange(db, targetDb, shardIdx, historyDbs.length, f.posted_from, f.posted_to, memStampKey);
      if (!inRange) {
        if (!keepTimeline) return EMPTY_ROLLUP;
        if (preTimeline) return {...EMPTY_ROLLUP, timeline: preTimeline};
        const qTlOnly = buildSql(fTimeline, now, true);
        const fFromTlOnly = facetFromSql(qTlOnly, fTimeline, true);
        const tlOnlyRes = await targetDb.prepare(
          `SELECT substr(o.posted_date, 1, 7) AS value, COUNT(*) AS count FROM ${fFromTlOnly}${qTlOnly.whereSql} AND o.posted_date IS NOT NULL GROUP BY value ORDER BY value DESC LIMIT 80`
        ).bind(...qTlOnly.params).all<{value: string | null; count: number}>();
        return {...EMPTY_ROLLUP, timeline: tlOnlyRes.results ?? []};
      }
    }
    const qTl = keepTimeline && !preTimeline ? buildSql(fTimeline, now, archivedTable, archiveDay) : q;
    const fFrom = facetFromSql(q, f, archivedTable);
    const fFromTl = keepTimeline && !preTimeline ? facetFromSql(qTl, fTimeline, archivedTable) : fFrom;

    // Single-scan materialized covering-index pass when timeline & facets share the same filter (or preTimeline is loaded):
    // cuts D1 covering-index scans from 5x to 1x on active opportunities (including unfiltered landing page) and filtered archive slices.
    const useSingleScan = (!keepTimeline || Boolean(preTimeline)) && fFrom !== q.from && (!archivedTable || !unfiltered) &&
      !(f.set_aside_codes.length === 1 && f.set_aside_codes[0] === "(Unspecified)" && !f.agency && !f.naics_codes.length && !f.notice_types.length && !f.office_state && !f.posted_from);
    if (useSingleScan) {
      const unionParts = [
        ...(preTimeline ? [] : ["SELECT * FROM (SELECT 'tl' AS k, ym AS value, COUNT(*) AS count FROM m WHERE ym IS NOT NULL GROUP BY ym ORDER BY ym DESC LIMIT 80)"]),
        "SELECT * FROM (SELECT 'ag' AS k, dep AS value, COUNT(*) AS count FROM m GROUP BY dep ORDER BY count DESC LIMIT 150)",
        "SELECT * FROM (SELECT 'nt' AS k, nt AS value, COUNT(*) AS count FROM m GROUP BY nt ORDER BY count DESC LIMIT 20)",
        "SELECT * FROM (SELECT 'sa' AS k, sa AS value, COUNT(*) AS count FROM m GROUP BY sa ORDER BY count DESC LIMIT 100)",
        "SELECT * FROM (SELECT 'na' AS k, na AS value, COUNT(*) AS count FROM m WHERE na IS NOT NULL AND na != '' GROUP BY na ORDER BY count DESC LIMIT 600)",
      ].join(" UNION ALL ");
      const singleRes = await targetDb.prepare(
        `WITH m AS MATERIALIZED (
           SELECT substr(o.posted_date, 1, 7) AS ym, o.department AS dep, o.notice_type AS nt, o.set_aside_code AS sa, o.naics_code AS na
           FROM ${fFrom}${q.whereSql}
         ) ${unionParts}`
      ).bind(...q.params).all<{k: string; value: string | null; count: number}>();
      const buckets: Record<string, {value: string | null; count: number}[]> = {tl: [], ag: [], nt: [], sa: [], na: []};
      for (const row of singleRes.results ?? []) {
        if (buckets[row.k]) buckets[row.k].push({value: row.value, count: Number(row.count ?? 0)});
      }
      const total = buckets.nt.reduce((s, r) => s + r.count, 0);
      const rollup: RollupShape = {
        total,
        timeline: preTimeline ?? buckets.tl,
        agency: buckets.ag,
        notice_type: buckets.nt,
        set_aside: buckets.sa,
        naics: buckets.na,
      };
      if (!archivedTable && unfiltered && activeOverviewKey) {
        setRollupMemCache(activeOverviewKey, rollup, 60_000);
      }
      return rollup;
    }

    const stmts = [
      ...(preTimeline ? [] : [targetDb.prepare(`SELECT substr(o.posted_date, 1, 7) AS value, COUNT(*) AS count FROM ${fFromTl}${qTl.whereSql} AND o.posted_date IS NOT NULL GROUP BY value ORDER BY value DESC LIMIT 80`).bind(...qTl.params)]),
      targetDb.prepare(`SELECT o.department AS value, COUNT(*) AS count FROM ${fFrom}${q.whereSql} GROUP BY value ORDER BY count DESC LIMIT 150`).bind(...q.params),
      targetDb.prepare(`SELECT o.notice_type AS value, COUNT(*) AS count FROM ${fFrom}${q.whereSql} GROUP BY value ORDER BY count DESC LIMIT 20`).bind(...q.params),
      targetDb.prepare(`SELECT o.set_aside_code AS value, COUNT(*) AS count FROM ${fFrom}${q.whereSql} GROUP BY value ORDER BY count DESC LIMIT 100`).bind(...q.params),
      targetDb.prepare(`SELECT o.naics_code AS value, COUNT(*) AS count FROM ${fFrom}${q.whereSql} AND o.naics_code IS NOT NULL AND o.naics_code != '' GROUP BY value ORDER BY count DESC LIMIT 600`).bind(...q.params),
    ];
    const batchRes = await runBatch(targetDb, stmts);
    const [tlRes, ag, nt, sa, na] = preTimeline ? [null, ...batchRes] : batchRes;
    const noticeTypeRows = (nt?.results ?? []) as {value: string | null; count: number}[];
    const total = noticeTypeRows.reduce((s, r) => s + Number(r.count ?? 0), 0);
    return {
      total,
      timeline: preTimeline ?? ((tlRes?.results ?? []) as {value: string | null; count: number}[]),
      agency: (ag?.results ?? []) as {value: string | null; count: number}[],
      notice_type: noticeTypeRows,
      set_aside: (sa?.results ?? []) as {value: string | null; count: number}[],
      naics: (na?.results ?? []) as {value: string | null; count: number}[],
    };
  };

  let archiveDegraded = false;
  const canUseMirroredArchive = wantArchived && archiveRollupSpec(f) !== null;
  const runHistDirect = async (): Promise<(RollupShape | null)[]> => {
    try {
      return await Promise.all(historyDbs.map((hdb, idx) => runFacetBatch(hdb, true, idx)));
    } catch (err) {
      if (f.scope === "both" && err instanceof HistoryOriginError) {
        archiveDegraded = true;
        return [];
      }
      throw err;
    }
  };
  const [heroStatus, actRollup, archiveDayRollup, mirroredCombinedArchive, directHistRollups, mirrorUsable] = await Promise.all([
    f.scope !== "archived"
      ? statusPromise.catch(err => {
          if (err instanceof HistoryOriginError) {
            archiveDegraded = true;
            return getGlobalHeroStatus(db, [], now, memStampKey);
          }
          throw err;
        })
      : statusPromise,
    wantActive ? runFacetBatch(db, false, -1) : Promise.resolve(null),
    f.scope !== "active" ? runFacetBatch(db, false, -1, true) : Promise.resolve(null),
    canUseMirroredArchive
      ? readPrecomputedArchiveRollup(db, -100, f, memStampKey, "load_status").catch(() => null)
      : Promise.resolve(null),
    wantArchived && !canUseMirroredArchive
      ? runHistDirect()
      : Promise.resolve(null),
    canUseMirroredArchive && checkArchive ? archiveUp(historyDbs[0], memStampKey !== null) : Promise.resolve(true),
  ]);
  let histRollups: (RollupShape | null)[] = [];
  if (wantArchived) {
    if (!mirrorUsable) {
      if (f.scope !== "both") throw archiveDownError();
      archiveDegraded = true;
    } else if (mirroredCombinedArchive) {
      histRollups = [mirroredCombinedArchive];
    } else if (directHistRollups !== null) {
      histRollups = directHistRollups;
    } else {
      histRollups = await runHistDirect();
    }
  }

  // While the archive is down the page shows live notices only.
  if (archiveDayRollup && !archiveDegraded) histRollups = [archiveDayRollup, ...histRollups];

  const activeTotal = actRollup?.total ?? 0;
  const archivedTotal = histRollups.reduce((sum, r) => sum + (r?.total ?? 0), 0);

  const collect = (key: keyof Omit<RollupShape, "total">) => ({
    active: actRollup?.[key] ?? [],
    archived: histRollups.flatMap(r => r?.[key] ?? []),
  });

  const timelineRaw = collect("timeline");
  const agencyRaw = collect("agency");
  const typeRaw = collect("notice_type");
  const setAsideRaw = collect("set_aside");
  const naicsRaw = collect("naics");

  const miss = activeTotal + archivedTotal === 0 && f.agency ? await agencyMissNote(db, f.agency_terms ?? [f.agency]) : undefined;
  return {
    ...(miss ? {notes: [miss.note], agency_suggestions: miss.suggestions} : {}),
    scope: f.scope,
    status: heroStatus,
    ...(archiveDegraded ? {archive_degraded: true, archive_degraded_reason: ARCHIVE_DEGRADED_REASON} : {}),
    totals: {
      total: activeTotal + archivedTotal,
      active: activeTotal,
      archived: archivedTotal,
    },
    timeline: mergeFacets(timelineRaw.active, timelineRaw.archived, 72, true),
    facets: {
      agency: mergeFacets(agencyRaw.active, agencyRaw.archived, 10),
      notice_type: mergeFacets(typeRaw.active, typeRaw.archived, 10),
      set_aside: mergeFacets(setAsideRaw.active, setAsideRaw.archived, 10),
      naics: mergeFacets(naicsRaw.active, naicsRaw.archived, 10).map(item => {
        const info = lookupNaics(item.value);
        return info ? {...item, description: info.title, ...(info.retired ? {retired_year: info.retired} : {})} : item;
      }),
    },
  };
}

function resolveExplorerSort(sp: URLSearchParams, f: FilterInput): "deadline" | "newest" | "relevance" {
  const rawSortParam = sp.get("sort")?.trim();
  const defaultSort = f.keywords ? "relevance" : f.scope === "active" ? "deadline" : "newest";
  const rawSort = (rawSortParam && rawSortParam !== "" ? rawSortParam : defaultSort).toLowerCase();
  if (rawSort !== "deadline" && rawSort !== "newest" && rawSort !== "relevance") {
    throw new ToolError('sort must be "deadline", "newest", or "relevance".');
  }
  return rawSort;
}

async function queryMergedSearch(
  db: Database,
  historyDbs: Database[],
  f: FilterInput,
  sort: "deadline" | "newest" | "relevance",
  fetchLimit: number,
  now: Date,
  memStampKey: string | null = null,
): Promise<{activeMatches: number; archivedMatches: number; total: number; merged: Row[]; archiveDegraded: boolean}> {
  const nowUtc = now.toISOString().slice(0, 19) + "Z";
  const noRespSet = new Set(NO_RESPONSE_TYPES);
  const noRespSqlList = NO_RESPONSE_TYPES.map(t => `'${t.replace(/'/g, "''")}'`).join(", ");

  const queryShard = async (targetDb: Database, archivedTable: boolean, shardIdx = 0, archiveDay = false): Promise<{archived: boolean; total: number; rows: Row[]}> => {
    const q = buildSql(f, now, archivedTable, archiveDay);
    if (q.emptyMatch) {
      return {archived: archivedTable, total: 0, rows: [] as Row[]};
    }
    if (archivedTable && (f.posted_from || f.posted_to)) {
      const inRange = await shardMatchesDateRange(db, targetDb, shardIdx, historyDbs.length, f.posted_from, f.posted_to, memStampKey);
      if (!inRange) {
        return {archived: true, total: 0, rows: [] as Row[]};
      }
    }
    const ftsTable = archivedTable ? "archived_opportunities_fts" : "opportunities_fts";
    const actionableExpr = archivedTable || archiveDay
      ? "0"
      : `(o.response_deadline_utc IS NOT NULL AND o.response_deadline_utc >= '${nowUtc}' AND o.notice_type NOT IN (${noRespSqlList}))`;
    const solEsc = q.solCandidate
      ? solicitationNumberForms(q.solCandidate).map(form => `'${form.replace(/'/g, "''")}'`)
      : null;
    const solIs = (esc: string[]) => esc.length === 1
      ? `o.solicitation_number = ${esc[0]} COLLATE NOCASE`
      : `(${esc.map(e => `o.solicitation_number = ${e} COLLATE NOCASE`).join(" OR ")})`;
    const liveMult = archivedTable ? "1.0" : "1.75";
    const relExpr = `(bm25(${ftsTable}, 10.0, 1.0) * ${liveMult} * (1.0 + 0.04 * MAX(0, MIN(6, COALESCE(CAST(substr(o.posted_date, 1, 4) AS INTEGER), 2020) - 2020))))`;
    const orderBy = sort === "relevance" && q.fts
      ? `${relExpr} ASC, o.posted_date DESC, o.posted_at DESC, o.notice_id ASC`
      : sort === "relevance" && solEsc
        ? `CASE WHEN ${solIs(solEsc)} THEN 0 ELSE 1 END ASC, o.posted_date DESC, o.posted_at DESC, o.notice_id ASC`
        : sort === "deadline" && !archivedTable
          ? `CASE WHEN ${actionableExpr} THEN 0 ELSE 1 END ASC, CASE WHEN ${actionableExpr} THEN o.response_deadline_utc END ASC, o.posted_date DESC, o.posted_at DESC, o.notice_id ASC`
          : "o.posted_date DESC, o.posted_at DESC, o.notice_id ASC";
    const rankSel = q.fts
      ? `, ${relExpr} AS _rank`
      : solEsc
        ? `, CASE WHEN ${solIs(solEsc)} THEN -1000 ELSE 0 END AS _rank`
        : "";
    const archSel = archivedTable ? ", o.archived_on" : ", o.archive_date";
    const selectColsBase = `o.notice_id, o.title, o.solicitation_number, o.notice_type, o.department, o.sub_tier, o.office,
                o.posted_date, o.posted_at, o.response_deadline, o.response_deadline_utc${archSel}, o.naics_code, o.psc_code,
                o.set_aside_code, o.set_aside, o.pop_city, o.pop_state, o.pop_country,
                o.office_city, o.office_state, o.award_number, o.award_date, o.award_amount, o.awardee`;
    const selectCols = `${selectColsBase}${rankSel}`;
    const useCoveringFacetWindow =
      archivedTable && !q.fts && !q.solCandidate && !q.isNoticeId && !f.deadline_from && !f.deadline_to &&
      Boolean(f.agency) && !canonicalDepartment(f.agency) && !canonicalSubTier(f.agency) && !parentSubTierForOfficeAgency(f.agency);
    // Deferred rowid join: evaluates WHERE + ORDER BY (including FTS5 BM25 ranking) inside covering B-tree indexes
    // without touching 5 KB main-table description pages for non-matching or non-top-N rows.
    const rowScanFrom = sortedRowScanFromSql(q, f, archivedTable);
    const ftsRidFrom = q.fts ? ridFacetFromSql(q, f, archivedTable) : null;
    const baseTable = archivedTable ? "archived_opportunities" : "opportunities";
    const ftsInnerOrder = sort === "relevance"
      ? "_rank ASC, _pd DESC, _pa DESC, _nid ASC"
      : sort === "deadline" && !archivedTable
        ? "CASE WHEN _act THEN 0 ELSE 1 END ASC, CASE WHEN _act THEN _dl END ASC, _pd DESC, _pa DESC, _nid ASC"
        : "_pd DESC, _pa DESC, _nid ASC";
    const ftsOuterOrder = sort === "relevance"
      ? "top._rank ASC, top._pd DESC, top._pa DESC, top._nid ASC"
      : sort === "deadline" && !archivedTable
        ? "CASE WHEN top._act THEN 0 ELSE 1 END ASC, CASE WHEN top._act THEN top._dl END ASC, top._pd DESC, top._pa DESC, top._nid ASC"
        : "top._pd DESC, top._pa DESC, top._nid ASC";
    const rowsStmt = useCoveringFacetWindow
      ? targetDb.prepare(
          `WITH cand AS MATERIALIZED (
             SELECT o.rowid AS _rid, COALESCE(o.posted_date, '') AS _pd
             FROM archived_opportunities o INDEXED BY ${f.agency_exact?.index ?? "arch_facets"}${q.whereSql}
           ),
           totals AS (
             SELECT COUNT(_rid) AS _n FROM cand
           ),
           cutoff AS (
             SELECT _pd FROM cand ORDER BY _pd DESC LIMIT 1 OFFSET ?
           ),
           top_rows AS (
             SELECT ${selectCols}
             FROM archived_opportunities o
             JOIN (SELECT _rid FROM cand WHERE _pd >= COALESCE((SELECT _pd FROM cutoff), '')) top ON o.rowid = top._rid
             ORDER BY ${orderBy}
             LIMIT ?
           )
           SELECT o.*, totals._n AS _cand_total
           FROM totals
           LEFT JOIN top_rows o ON 1 = 1
           ORDER BY ${orderBy}`
        ).bind(...q.params, Math.max(0, fetchLimit - 1), fetchLimit)
      : ftsRidFrom
        ? targetDb.prepare(
            `WITH fts_hits AS MATERIALIZED (
               SELECT o.rowid AS _rid${sort === "relevance" ? `, ${relExpr} AS _rank` : ""},
                      o.posted_date AS _pd, o.posted_at AS _pa, o.notice_id AS _nid${sort === "deadline" && !archivedTable ? `, ${actionableExpr} AS _act, o.response_deadline_utc AS _dl` : ""}
               FROM ${ftsRidFrom}${q.whereSql}
             ),
             totals AS (
               SELECT COUNT(_rid) AS _n FROM fts_hits
             ),
             top_ids AS (
               SELECT _rid${sort === "relevance" ? ", _rank" : ""}, _pd, _pa, _nid${sort === "deadline" && !archivedTable ? ", _act, _dl" : ""}
               FROM fts_hits
               ORDER BY ${ftsInnerOrder}
               LIMIT ?
             ),
             top_rows AS (
               SELECT ${selectColsBase}${sort === "relevance" ? ", top._rank" : ""}, top._pd, top._pa, top._nid${sort === "deadline" && !archivedTable ? ", top._act, top._dl" : ""}
               FROM top_ids top
               JOIN ${baseTable} o ON o.rowid = top._rid
             )
             SELECT o.*, totals._n AS _cand_total
             FROM totals
             LEFT JOIN top_rows o ON 1 = 1
             ORDER BY ${ftsOuterOrder.replace(/\btop\./g, "o.")}`
          ).bind(...q.params, fetchLimit)
      : (!q.fts && !q.solCandidate)
        ? targetDb.prepare(
            `SELECT ${selectCols}
             FROM (SELECT o.rowid AS _rid FROM ${rowScanFrom}${q.whereSql} ORDER BY ${orderBy} LIMIT ?) top
             JOIN ${q.from} ON o.rowid = top._rid
             ORDER BY ${orderBy}`
          ).bind(...q.params, fetchLimit)
        : targetDb.prepare(
            `SELECT ${selectCols}
             FROM ${q.from}${q.whereSql}
             ORDER BY ${orderBy}
             LIMIT ?`
          ).bind(...q.params, fetchLimit);

    if (useCoveringFacetWindow || ftsRidFrom) {
      const rowsRes = await rowsStmt.all<Row>();
      const rawRows = (rowsRes.results ?? []) as Row[];
      const total = Number(rawRows[0]?._cand_total ?? 0);
      const cleanRows = rawRows
        .filter(r => r.notice_id != null)
        .map(({_cand_total: _t, _pd: _p, _pa: _a, _nid: _n, _act: _ac, _dl: _d, ...rest}) => ({...rest, _archived: archivedTable}));
      return {archived: archivedTable, total, rows: cleanRows};
    }

    // Fast pre-computed archive count for unfiltered, Notice Type, and Set-Aside filters (avoids scanning 600K+ rows for COUNT(*)).
    if (archivedTable && archiveRollupSpec(f) !== null) {
      const [preRollup, rowsRes] = await Promise.all([
        readPrecomputedArchiveRollup(targetDb, shardIdx, f, memStampKey),
        rowsStmt.all<Row>(),
      ]);
      if (preRollup) {
        return {
          archived: archivedTable,
          total: preRollup.total,
          rows: ((rowsRes.results ?? []) as Row[]).map(r => ({...r, _archived: archivedTable})),
        };
      }
      const countFrom = facetFromSql(q, f, archivedTable);
      const countRes = await targetDb.prepare(`SELECT COUNT(*) AS n FROM ${countFrom}${q.whereSql}`).bind(...q.params).all<Row>();
      return {
        archived: archivedTable,
        total: Number((countRes.results?.[0] as Row | undefined)?.n ?? 0),
        rows: ((rowsRes.results ?? []) as Row[]).map(r => ({...r, _archived: archivedTable})),
      };
    }

    const countFrom = facetFromSql(q, f, archivedTable);
    const [countRes, rowsRes] = await runBatch(targetDb, [
      targetDb.prepare(`SELECT COUNT(*) AS n FROM ${countFrom}${q.whereSql}`).bind(...q.params),
      rowsStmt,
    ]);
    return {
      archived: archivedTable,
      total: Number((countRes.results?.[0] as Row | undefined)?.n ?? 0),
      rows: ((rowsRes.results ?? []) as Row[]).map(r => ({...r, _archived: archivedTable})),
    };
  };

  const wantActive = f.scope === "both" || f.scope === "active";
  const wantArchived = (f.scope === "both" || f.scope === "archived") && historyDbs.length > 0;
  const archiveDayQuery = f.scope !== "active"
    ? queryShard(db, false, -1, true).then(r => ({...r, archived: true, rows: r.rows.map(row => markArchivedOnSam(row, now))}))
    : Promise.resolve(null);
  archiveDayQuery.catch(() => {}); // awaited below; a failure in between must not go unhandled
  let archiveDegraded = false;
  let shardResults: {archived: boolean; total: number; rows: Row[]}[];

  const runHistoryShards = async (): Promise<{archived: boolean; total: number; rows: Row[]}[]> => {
    try {
      return await Promise.all(historyDbs.map((hdb, idx) => queryShard(hdb, true, idx)));
    } catch (err) {
      if (f.scope === "both" && err instanceof HistoryOriginError) {
        archiveDegraded = true;
        return [];
      }
      throw err;
    }
  };

  // Fast Path A: Unfiltered landing page (pages 1-2, sort=newest or sort=deadline) reads top-50 archive rows & total directly from hot active DB (0 queries to 6 GB archive replicas!).
  const tryFastPathA = wantArchived && isUnfiltered(f) && fetchLimit <= 50 && (sort === "newest" || sort === "deadline");
  const [mirroredOverviewRollup, mirroredTop50, fastPathActive, mirrorUsable] = tryFastPathA
    ? await Promise.all([
        readPrecomputedArchiveRollup(db, -100, f, memStampKey, "load_status").catch(() => null),
        readMirroredLatestArchiveRows(db, memStampKey),
        wantActive ? queryShard(db, false, -1) : Promise.resolve(null),
        archiveUp(historyDbs[0], memStampKey !== null),
      ])
    : [null, null, null, true];

  if (!mirrorUsable) {
    if (f.scope !== "both") throw archiveDownError();
    archiveDegraded = true;
    shardResults = fastPathActive ? [fastPathActive] : [];
  } else if (mirroredOverviewRollup && mirroredTop50) {
    shardResults = [
      ...(fastPathActive ? [fastPathActive] : []),
      {archived: true, total: mirroredOverviewRollup.total, rows: mirroredTop50.slice(0, fetchLimit)},
    ];
  } else if (wantArchived && historyDbs.length > 1 && (sort === "newest" || sort === "deadline")) {
    // Fast Path B: Short-circuit the 6.35 GB Years 4-6 shard (2020-2023) whenever Years 1-3 (2024-2026) already fills fetchLimit with newer rows and combined archive total is mirrored!
    const [combinedRollup, mirroredBounds] = await Promise.all([
      readPrecomputedArchiveRollup(db, -100, f, memStampKey, "load_status").catch(() => null),
      readMirroredArchiveBounds(db, memStampKey),
    ]);
    const olderMaxDate = mirroredBounds?.[1]?.maxDate ?? null;
    if (combinedRollup && olderMaxDate) {
      const [actRes, hist0Res] = await Promise.all([
        wantActive ? queryShard(db, false, -1) : Promise.resolve(null),
        queryShard(historyDbs[0], true, 0).catch(err => {
          if (f.scope === "both" && err instanceof HistoryOriginError) {
            archiveDegraded = true;
            return null;
          }
          throw err;
        }),
      ]);
      if (!hist0Res) {
        shardResults = [...(actRes ? [actRes] : [])];
      } else {
        const oldestHist0Date = hist0Res.rows.length > 0
          ? String(hist0Res.rows[hist0Res.rows.length - 1].posted_date ?? "")
          : "";
        if (hist0Res.rows.length >= fetchLimit && oldestHist0Date > olderMaxDate) {
          shardResults = [
            ...(actRes ? [actRes] : []),
            {archived: true, total: combinedRollup.total, rows: hist0Res.rows},
          ];
        } else {
          const hist1Res = await queryShard(historyDbs[1], true, 1).catch(err => {
            if (f.scope === "both" && err instanceof HistoryOriginError) {
              archiveDegraded = true;
              return null;
            }
            throw err;
          });
          shardResults = [
            ...(actRes ? [actRes] : []),
            ...(hist1Res ? [{archived: true, total: combinedRollup.total, rows: [...hist0Res.rows, ...hist1Res.rows]}] : []),
          ];
        }
      }
    } else {
      const [actRes, histRes] = await Promise.all([
        wantActive ? queryShard(db, false, -1) : Promise.resolve(null),
        runHistoryShards(),
      ]);
      shardResults = [...(actRes ? [actRes] : []), ...histRes];
    }
  } else {
    const [actRes, histRes] = await Promise.all([
      wantActive ? queryShard(db, false, -1) : Promise.resolve(null),
      wantArchived ? runHistoryShards() : Promise.resolve([] as {archived: boolean; total: number; rows: Row[]}[]),
    ]);
    shardResults = [...(actRes ? [actRes] : []), ...histRes];
  }
  // While the archive is down the page shows live notices only.
  const archiveDayRes = await archiveDayQuery;
  if (archiveDayRes && !archiveDegraded) shardResults = [archiveDayRes, ...shardResults];
  let activeMatches = 0;
  let archivedMatches = 0;
  const merged: Row[] = [];
  // While a data load lands, a notice can sit in both the live and archive tables
  // for a few minutes. Live rows come first, so the live copy wins.
  const seenIds = new Set<string>();
  for (const sr of [...shardResults].sort((a, b) => Number(a.archived) - Number(b.archived))) {
    if (sr.archived) archivedMatches += sr.total;
    else activeMatches += sr.total;
    for (const r of sr.rows) {
      const id = String(r.notice_id ?? "");
      if (id && seenIds.has(id)) continue;
      if (id) seenIds.add(id);
      merged.push(r);
    }
  }

  const isActionable = (r: Row) =>
    !r._archived && Boolean(r.response_deadline_utc && String(r.response_deadline_utc) >= nowUtc && !noRespSet.has(String(r.notice_type ?? "")));

  merged.sort((a, b) => {
    if (sort === "relevance" && f.keywords) {
      const ra = Number(a._rank ?? 0), rb = Number(b._rank ?? 0);
      if (ra !== rb) return ra - rb;
    }
    if (sort === "deadline") {
      const aa = isActionable(a), ab = isActionable(b);
      if (aa !== ab) return aa ? -1 : 1;
      if (aa && ab) {
        const da = String(a.response_deadline_utc), dbv = String(b.response_deadline_utc);
        if (da !== dbv) return da.localeCompare(dbv);
      }
    }
    const pa = String(a.posted_date ?? ""), pb = String(b.posted_date ?? "");
    if (pa !== pb) return pb.localeCompare(pa);
    const ta = String(a.posted_at ?? ""), tb = String(b.posted_at ?? "");
    if (ta !== tb) return tb.localeCompare(ta);
    return String(a.notice_id ?? "").localeCompare(String(b.notice_id ?? ""));
  });

  return {activeMatches, archivedMatches, total: activeMatches + archivedMatches, merged, archiveDegraded};
}

/** Handles GET /api/explorer/search — live search across Present, Historical (all 6-year shards), or Both.
 * Uses the exact same buildSql() predicate as handleOverview across all scopes so summary/chart totals and
 * search result counts always match 100%. */
async function handleSearch(db: Database, historyDbs: Database[], sp: URLSearchParams, now: Date, memStampKey: string | null = null) {
  const f = await resolveFilterAgency(db, parseFilters(sp), historyDbs);
  const sort = resolveExplorerSort(sp, f);
  const limit = parseIntParam(sp.get("limit"), "limit", 25, 1, 50);
  const offset = parseIntParam(sp.get("offset"), "offset", 0, 0, MAX_SEARCH_WINDOW - 1);
  const fetchLimit = Math.min(offset + limit, MAX_SEARCH_WINDOW);

  const {activeMatches, archivedMatches, total, merged, archiveDegraded} = await queryMergedSearch(db, historyDbs, f, sort, fetchLimit, now, memStampKey);
  const pageRows = merged.slice(offset, Math.min(offset + limit, MAX_SEARCH_WINDOW));
  const opportunities = pageRows.map(r => {
    const naicsInfo = lookupNaics(r.naics_code);
    return {
      notice_id: r.notice_id,
      archived: Boolean(r._archived),
      ...(r._archived ? {archived_on: r.archived_on} : {}),
      title: r.title,
      solicitation_number: r.solicitation_number,
      notice_type: r.notice_type,
      department: r.department,
      sub_tier: r.sub_tier,
      office: r.office,
      posted_date: r.posted_date,
      response_deadline: r.response_deadline,
      naics_code: r.naics_code,
      ...(naicsInfo ? {
        naics_description: naicsInfo.title,
        ...(naicsInfo.retired ? {naics_retired_year: naicsInfo.retired} : {}),
      } : {}),
      psc_code: r.psc_code,
      set_aside_code: r.set_aside_code,
      set_aside: r.set_aside,
      office_state: r.office_state,
      pop_state: r.pop_state,
      award: (r.award_number || r.awardee || r.award_amount != null)
        ? {number: r.award_number, date: r.award_date, amount: r.award_amount, awardee: r.awardee}
        : null,
      sam_gov_url: `https://sam.gov/opp/${r.notice_id}/view`,
    };
  });

  const effectiveMax = Math.min(total, MAX_SEARCH_WINDOW);
  const miss = total === 0 && f.agency ? await agencyMissNote(db, f.agency_terms ?? [f.agency]) : undefined;
  // Other spellings from the reviewed list (keyword-variants.ts), suggested only: the matches above are unchanged.
  const spellings = f.keywords && total < FEW_MATCHES ? keywordSuggestions(f.keywords) : [];
  const notes = [
    ...(miss ? [miss.note] : []),
    ...(spellings.length ? [`Keywords match words as written, and other spellings of these keywords are common. Also try ${spellings.map(t => JSON.stringify(t)).join(" or ")}.`] : []),
  ];
  return {
    ...(notes.length ? {notes} : {}),
    ...(miss ? {agency_suggestions: miss.suggestions} : {}),
    ...(spellings.length ? {keyword_suggestions: spellings} : {}),
    total_matches: total,
    active_matches: activeMatches,
    archived_matches: archivedMatches,
    returned: opportunities.length,
    offset,
    max_window: MAX_SEARCH_WINDOW,
    has_more: offset + opportunities.length < effectiveMax,
    ...(archiveDegraded ? {archive_degraded: true, archive_degraded_reason: ARCHIVE_DEGRADED_REASON} : {}),
    opportunities,
  };
}

const CSV_COLUMNS = [
  "status", "notice_id", "solicitation_number", "title", "notice_type",
  "posted_date", "response_deadline", "archived_on",
  "department", "sub_tier", "office", "office_state", "pop_state",
  "naics_code", "naics_description", "psc_code",
  "set_aside_code", "set_aside",
  "award_number", "award_date", "award_amount", "awardee",
  "sam_gov_url",
] as const;

function csvCell(val: unknown): string {
  if (val === null || val === undefined || val === "") return "";
  if (typeof val === "number") return Number.isFinite(val) ? String(val) : "";
  let s = String(val);
  // Prevent Excel/Sheets formula execution or #NAME? errors on SAM titles starting with --, =, +, or @
  if (/^[=+@\t\r]/.test(s) || (/^-/.test(s) && !/^-\d+(\.\d+)?$/.test(s))) {
    s = " " + s;
  }
  if (/[",\r\n]/.test(s)) {
    return `"${s.replace(/"/g, '""')}"`;
  }
  return s;
}

function buildExportFilename(f: FilterInput, now: Date, exportedRows: number, total: number, ext: "csv" | "md"): string {
  const parts: string[] = ["sam-explorer"];
  const addSlug = (raw?: string) => {
    if (!raw || parts.length >= 4) return;
    const slug = raw.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 22).replace(/-+$/g, "");
    if (slug) parts.push(slug);
  };
  if (f.scope !== "both") addSlug(f.scope === "active" ? "live" : "archive");
  addSlug(f.agency);
  addSlug(f.notice_types[0]);
  addSlug(f.naics_codes[0]);
  addSlug(f.psc_codes[0]);
  addSlug(f.set_aside_codes[0]);
  addSlug(f.office_state);
  addSlug(f.keywords);
  if (total > exportedRows && exportedRows > 0) {
    parts.push(`top-${exportedRows}-of-${total}`);
  }
  parts.push(now.toISOString().slice(0, 10));
  return `${parts.join("-")}.${ext}`;
}

interface CsvExportPayload {
  csv: string;
  filename: string;
  total: number;
  exportedRows: number;
  archiveDegraded: boolean;
}

interface MdExportPayload {
  markdown: string;
  filename: string;
  total: number;
  exportedRows: number;
  archiveDegraded: boolean;
}

function mdLineText(val: unknown): string {
  if (val === null || val === undefined) return "";
  return String(val).replace(/\r?\n+/g, " ").replace(/\s+/g, " ").trim();
}

function formatMdCurrency(val: unknown): string {
  const raw = mdLineText(val);
  if (!raw) return "";
  const num = Number(raw.replace(/[$,\s]/g, ""));
  if (!Number.isFinite(num)) return raw;
  const hasCents = Math.abs(num - Math.trunc(num)) > 1e-9;
  return "$" + num.toLocaleString("en-US", {
    minimumFractionDigits: hasCents ? 2 : 0,
    maximumFractionDigits: hasCents ? 2 : 0,
  });
}

/** Handles GET /api/explorer/export.csv — RFC 4180 UTF-8 (with BOM) CSV export of up to 5,000 matching notices. */
async function handleExportCsv(db: Database, historyDbs: Database[], sp: URLSearchParams, now: Date, memStampKey: string | null = null): Promise<CsvExportPayload> {
  const f = await resolveFilterAgency(db, parseFilters(sp), historyDbs);
  const sort = resolveExplorerSort(sp, f);
  const limit = parseIntParam(sp.get("limit"), "limit", MAX_SEARCH_WINDOW, 1, MAX_SEARCH_WINDOW);
  const {total, merged, archiveDegraded} = await queryMergedSearch(db, historyDbs, f, sort, limit, now, memStampKey);
  const slice = merged.slice(0, limit);

  const lines: string[] = [CSV_COLUMNS.join(",")];
  for (const r of slice) {
    const naicsInfo = lookupNaics(r.naics_code);
    const naicsDesc = naicsInfo
      ? (naicsInfo.retired ? `${naicsInfo.title} (Retired ${naicsInfo.retired})` : naicsInfo.title)
      : "";
    lines.push([
      csvCell(r._archived ? "Archived" : "Live"),
      csvCell(r.notice_id),
      csvCell(r.solicitation_number),
      csvCell(r.title),
      csvCell(r.notice_type),
      csvCell(r.posted_date),
      csvCell(r.response_deadline),
      csvCell(r._archived ? r.archived_on : ""),
      csvCell(r.department),
      csvCell(r.sub_tier),
      csvCell(r.office),
      csvCell(r.office_state),
      csvCell(r.pop_state),
      csvCell(r.naics_code),
      csvCell(naicsDesc),
      csvCell(r.psc_code),
      csvCell(r.set_aside_code),
      csvCell(r.set_aside),
      csvCell(r.award_number),
      csvCell(r.award_date),
      csvCell(r.award_amount),
      csvCell(r.awardee),
      csvCell(r.notice_id ? `https://sam.gov/opp/${r.notice_id}/view` : ""),
    ].join(","));
  }

  return {
    csv: "\uFEFF" + lines.join("\r\n") + "\r\n",
    filename: buildExportFilename(f, now, slice.length, total, "csv"),
    total,
    exportedRows: slice.length,
    archiveDegraded,
  };
}

/** Handles GET /api/explorer/export.md — LLM- and notebook-ready Markdown export of up to 5,000 matching notices. */
async function handleExportMd(db: Database, historyDbs: Database[], sp: URLSearchParams, now: Date, memStampKey: string | null = null): Promise<MdExportPayload> {
  const f = await resolveFilterAgency(db, parseFilters(sp), historyDbs);
  const sort = resolveExplorerSort(sp, f);
  const limit = parseIntParam(sp.get("limit"), "limit", MAX_SEARCH_WINDOW, 1, MAX_SEARCH_WINDOW);
  const {total, merged, archiveDegraded} = await queryMergedSearch(db, historyDbs, f, sort, limit, now, memStampKey);
  const slice = merged.slice(0, limit);

  const filterSummary: string[] = [];
  if (f.keywords) filterSummary.push(`Keywords: \`${mdLineText(f.keywords)}\``);
  if (f.agency) filterSummary.push(`Agency: ${mdLineText(f.agency)}`);
  if (f.naics_codes.length) filterSummary.push(`NAICS: ${f.naics_codes.join(", ")}`);
  if (f.psc_codes.length) filterSummary.push(`PSC: ${f.psc_codes.join(", ")}`);
  if (f.notice_types.length) filterSummary.push(`Notice Type: ${f.notice_types.join(", ")}`);
  if (f.set_aside_codes.length) filterSummary.push(`Set-Aside: ${f.set_aside_codes.join(", ")}`);
  if (f.office_state) filterSummary.push(`Office State: ${f.office_state}`);
  if (f.place_of_performance_state) filterSummary.push(`Place of Performance: ${f.place_of_performance_state}`);
  if (f.posted_from || f.posted_to) filterSummary.push(`Posted: ${f.posted_from ?? "..."} to ${f.posted_to ?? "..."}`);
  if (f.deadline_from || f.deadline_to) filterSummary.push(`Deadline: ${f.deadline_from ?? "..."} to ${f.deadline_to ?? "..."}`);
  if (f.open_only) filterSummary.push("Open only");
  if (f.closed_only) filterSummary.push("Closed only");

  const scopeLabel = archiveDegraded ? "Live only (6-year archive temporarily unavailable)" : f.scope === "active" ? "Live only" : f.scope === "archived" ? "Archived only" : "Live and Archived";
  const blocks: string[] = [
    "# SAM.gov Explorer Export",
    "",
    `- **Generated:** ${now.toISOString()}`,
    `- **Source:** https://1102tools.com/sam-explorer`,
    `- **Scope:** ${scopeLabel}`,
    `- **Sort:** ${sort}`,
    `- **Matches:** ${slice.length.toLocaleString("en-US")} of ${total.toLocaleString("en-US")}${total > slice.length ? ` (capped at top ${slice.length.toLocaleString("en-US")})` : ""}`,
  ];
  if (filterSummary.length) {
    blocks.push(`- **Filters:** ${filterSummary.join(" | ")}`);
  }
  blocks.push("", "---");

  for (let i = 0; i < slice.length; i++) {
    const r = slice[i];
    const title = mdLineText(r.title) || "(Untitled Notice)";
    const status = r._archived
      ? (r.archived_on ? `Archived (${mdLineText(r.archived_on)})` : "Archived")
      : "Live";
    const agencyParts = [r.department, r.sub_tier, r.office].map(mdLineText).filter(Boolean);
    const naicsInfo = lookupNaics(r.naics_code);
    const naicsDesc = naicsInfo
      ? (naicsInfo.retired ? `${naicsInfo.title} (Retired ${naicsInfo.retired})` : naicsInfo.title)
      : "";
    const naicsText = r.naics_code ? (naicsDesc ? `${mdLineText(r.naics_code)} (${naicsDesc})` : mdLineText(r.naics_code)) : "";
    const setAsideText = r.set_aside && r.set_aside_code && mdLineText(r.set_aside) !== mdLineText(r.set_aside_code)
      ? `${mdLineText(r.set_aside)} (${mdLineText(r.set_aside_code)})`
      : mdLineText(r.set_aside || r.set_aside_code);
    const samUrl = r.notice_id ? `https://sam.gov/opp/${mdLineText(r.notice_id)}/view` : "";

    blocks.push("", `## ${i + 1}. ${title}`, "");
    blocks.push(`- **Status:** ${status}`);
    if (r.notice_type) blocks.push(`- **Type:** ${mdLineText(r.notice_type)}`);
    if (r.solicitation_number) blocks.push(`- **Solicitation #:** ${mdLineText(r.solicitation_number)}`);
    if (r.notice_id) blocks.push(`- **Notice ID:** ${mdLineText(r.notice_id)}`);
    if (r.posted_date) blocks.push(`- **Posted:** ${mdLineText(r.posted_date)}`);
    if (r.response_deadline) blocks.push(`- **Response Deadline:** ${mdLineText(r.response_deadline)}`);
    if (agencyParts.length) blocks.push(`- **Agency:** ${agencyParts.join(" / ")}`);
    if (r.office_state) blocks.push(`- **Office State:** ${mdLineText(r.office_state)}`);
    if (r.pop_state) blocks.push(`- **Place of Performance:** ${mdLineText(r.pop_state)}`);
    if (naicsText) blocks.push(`- **NAICS:** ${naicsText}`);
    if (r.psc_code) blocks.push(`- **PSC:** ${mdLineText(r.psc_code)}`);
    if (setAsideText) blocks.push(`- **Set-Aside:** ${setAsideText}`);
    if (r.award_number || r.award_date || r.award_amount || r.awardee) {
      const awardParts: string[] = [];
      if (r.awardee) awardParts.push(`Awardee: ${mdLineText(r.awardee)}`);
      if (r.award_amount !== null && r.award_amount !== undefined && r.award_amount !== "") awardParts.push(`Amount: ${formatMdCurrency(r.award_amount)}`);
      if (r.award_number) awardParts.push(`Award #: ${mdLineText(r.award_number)}`);
      if (r.award_date) awardParts.push(`Date: ${mdLineText(r.award_date)}`);
      blocks.push(`- **Award:** ${awardParts.join(" | ")}`);
    }
    if (samUrl) blocks.push(`- **SAM.gov URL:** ${samUrl}`);
  }

  return {
    markdown: blocks.join("\n") + "\n",
    filename: buildExportFilename(f, now, slice.length, total, "md"),
    total,
    exportedRows: slice.length,
    archiveDegraded,
  };
}

/** Handles GET /api/explorer/changes — recent daily silent edits tracked in opportunity_changes. */
async function handleChanges(db: Database, historyDb: Database | undefined, sp: URLSearchParams) {
  const limit = parseIntParam(sp.get("limit"), "limit", 25, 1, 50);
  const offset = parseIntParam(sp.get("offset"), "offset", 0, 0, MAX_SEARCH_WINDOW - 1);
  const department = (sp.get("agency") ?? "").trim().slice(0, 200);
  const naicsList = parseList(sp.get("naics_codes"), "naics_codes", undefined, /^\d{2,6}$/, "a 2- to 6-digit NAICS code");
  const keywords = (sp.get("keywords") ?? "").trim().slice(0, 200);
  const dateFrom = parseDateParam(sp.get("date_from"), "date_from");
  const dateTo = parseDateParam(sp.get("date_to"), "date_to");
  const rawIncludeDiffs = (sp.get("include_diffs") ?? "").trim().toLowerCase();
  const includeDiffs = rawIncludeDiffs === "1" || rawIncludeDiffs === "true";
  if (dateFrom && dateTo && dateFrom > dateTo) {
    throw new ToolError("date_from must be on or before date_to.");
  }
  if (!historyDb) {
    return {total: 0, returned: 0, offset, max_window: MAX_SEARCH_WINDOW, has_more: false, changes: []};
  }

  let useFts = false;
  let emptyMatch = false;
  const where: string[] = [];
  const params: unknown[] = [];

  const isCanonDeptChange = Boolean(canonicalDepartment(department));
  const isCanonSubTierChange = !isCanonDeptChange && Boolean(canonicalSubTier(department) || parentSubTierForOfficeAgency(department));
  if (department && (isCanonDeptChange || isCanonSubTierChange)) {
    const ap = agencyPredicate(department, ["c.department", "c.sub_tier", "c.office"]);
    where.push(ap.sql);
    params.push(...ap.params);
  }
  if (naicsList.length) {
    const clauses: string[] = [];
    for (const code of naicsList) {
      if (code.length >= 6) {
        clauses.push("c.naics_code = ?");
        params.push(code);
      } else {
        const upper = code.slice(0, -1) + String.fromCharCode(code.charCodeAt(code.length - 1) + 1);
        clauses.push("(c.naics_code >= ? AND c.naics_code < ?)");
        params.push(code, upper);
      }
    }
    where.push(`(${clauses.join(" OR ")})`);
  }
  if (dateFrom) {
    where.push("c.detected_date >= ?");
    params.push(dateFrom);
  }
  if (dateTo) {
    where.push("c.detected_date <= ?");
    params.push(dateTo);
  }
  if (department && !isCanonDeptChange && !isCanonSubTierChange) {
    const ap = agencyListPredicate(await resolveAgencyTerms(db, department), ["c.department", "c.sub_tier", "c.office"]);
    where.push(ap.sql);
    params.push(...ap.params);
  }
  const isNoticeIdKw = Boolean(keywords) && NOTICE_ID_RE.test(keywords);
  if (keywords) {
    if (isNoticeIdKw) {
      where.push("c.notice_id = ?");
      params.push(keywords.toLowerCase());
    } else {
      const ftsMatch = ftsQuery(keywords, EXPLORER_FTS);
      if (ftsMatch) {
        where.push("opportunity_changes_fts MATCH ?");
        params.push(ftsMatch);
        useFts = true;
      } else {
        emptyMatch = true;
      }
    }
  }
  if (emptyMatch) {
    return {total: 0, returned: 0, offset, max_window: MAX_SEARCH_WINDOW, has_more: false, changes: []};
  }

  const whereSql = where.length ? ` WHERE ${where.join(" AND ")}` : "";
  const diffSelect = includeDiffs
    ? "c.description_diff"
    : "(c.description_diff IS NOT NULL AND c.description_diff != '') AS _has_diff";
  const selectCols = `c.id, c.notice_id, c.solicitation_number, c.detected_date, c.detected_at,
                      c.department, c.sub_tier, c.office, c.naics_code,
                      c.changed_fields, c.old_values, c.new_values, ${diffSelect},
                      a.title AS _arch_title, a.notice_type AS _arch_notice_type,
                      a.posted_date AS _arch_posted_date, a.archived_on AS _arch_archived_on`;

  // Deferred-rowid join: evaluate WHERE + ORDER BY strictly inside covering B-tree indexes
  // (chg_fts_cover for FTS, chg_dept_detected for canonical departments, chg_detected otherwise)
  // so SQLite never touches 16 KB description_diff main-table pages for non-top-N rows, and
  // LEFT JOIN archived_opportunities inline to avoid a second sequential Origin round-trip.
  // For FTS queries, materialize fts_hits once (COUNT(_id), never COUNT(*)) to avoid running FTS5 twice.
  let total: number;
  let rows: Row[];
  if (useFts) {
    const ftsCoverFrom = "opportunity_changes_fts JOIN opportunity_changes c INDEXED BY chg_fts_cover ON c.id = opportunity_changes_fts.rowid";
    const ftsSingleStmt = historyDb.prepare(
      `WITH fts_hits AS MATERIALIZED (
         SELECT c.id AS _id, c.detected_date AS _dd
         FROM ${ftsCoverFrom}${whereSql}
       ),
       totals AS (
         SELECT COUNT(_id) AS _n FROM fts_hits
       ),
       top_ids AS (
         SELECT _id, _dd
         FROM fts_hits
         ORDER BY _dd DESC, _id DESC
         LIMIT ? OFFSET ?
       ),
       top_rows AS (
         SELECT ${selectCols}, top._dd AS _sort_dd, top._id AS _sort_id
         FROM top_ids top
         JOIN opportunity_changes c ON c.id = top._id
         LEFT JOIN archived_opportunities a ON a.notice_id = c.notice_id
       )
       SELECT o.*, totals._n AS _cand_total
       FROM totals
       LEFT JOIN top_rows o ON 1 = 1
       ORDER BY o._sort_dd DESC, o._sort_id DESC`
    ).bind(...params, limit, offset);
    const rowsRes = await ftsSingleStmt.all<Row>();
    const rawRows = (rowsRes.results ?? []) as Row[];
    total = Number(rawRows[0]?._cand_total ?? 0);
    rows = rawRows
      .filter(r => r.id != null)
      .map(({_cand_total: _t, _sort_dd: _sd, _sort_id: _si, ...rest}) => rest);
  } else {
    const nonFtsFrom = isNoticeIdKw
      ? "opportunity_changes c"
      : isCanonDeptChange
        ? "opportunity_changes c INDEXED BY chg_dept_detected"
        : isCanonSubTierChange
          ? "opportunity_changes c INDEXED BY chg_subtier_detected"
          : "opportunity_changes c INDEXED BY chg_detected";
    const countStmt = historyDb.prepare(`SELECT COUNT(*) AS n FROM ${nonFtsFrom}${whereSql}`).bind(...params);
    const rowsStmt = historyDb.prepare(
      `SELECT ${selectCols}
       FROM (
         SELECT c.id AS _id, c.detected_date AS _dd
         FROM ${nonFtsFrom}${whereSql}
         ORDER BY c.detected_date DESC, c.id DESC
         LIMIT ? OFFSET ?
       ) top
       JOIN opportunity_changes c ON c.id = top._id
       LEFT JOIN archived_opportunities a ON a.notice_id = c.notice_id
       ORDER BY top._dd DESC, top._id DESC`
    ).bind(...params, limit, offset);
    const [countRes, rowsRes] = await runBatch(historyDb, [countStmt, rowsStmt]);
    total = Number((countRes.results?.[0] as Row | undefined)?.n ?? 0);
    rows = (rowsRes.results ?? []) as Row[];
  }
  const effectiveMax = Math.min(total, MAX_SEARCH_WINDOW);
  if (!rows.length) {
    return {total, returned: 0, offset, max_window: MAX_SEARCH_WINDOW, has_more: false, changes: []};
  }

  // Enrich with active D1 metadata (archived metadata already joined inline from historyDb).
  const ids = [...new Set(rows.map(r => r.notice_id))];
  const placeholders = ids.map(() => "?").join(", ");
  const actMeta = await db
    .prepare(`SELECT notice_id, title, notice_type, posted_date FROM opportunities WHERE notice_id IN (${placeholders})`)
    .bind(...ids)
    .all<Row>();
  const metaMap = new Map<string, {title: string; notice_type: string; posted_date: string; archived: boolean; archived_on?: string}>();
  for (const r of rows) {
    if (r._arch_title != null || r._arch_notice_type != null || r._arch_archived_on != null) {
      metaMap.set(r.notice_id, {
        title: r._arch_title,
        notice_type: r._arch_notice_type,
        posted_date: r._arch_posted_date,
        archived: true,
        archived_on: r._arch_archived_on,
      });
    }
  }
  for (const r of actMeta.results ?? []) {
    metaMap.set(r.notice_id, {title: r.title, notice_type: r.notice_type, posted_date: r.posted_date, archived: false});
  }

  const safeJson = (s: string) => {
    try { return JSON.parse(s); } catch { return null; }
  };

  return {
    total,
    returned: rows.length,
    offset,
    max_window: MAX_SEARCH_WINDOW,
    has_more: offset + rows.length < effectiveMax,
    changes: rows.map(r => {
      const m = metaMap.get(r.notice_id);
      return {
        id: r.id,
        notice_id: r.notice_id,
        solicitation_number: r.solicitation_number,
        title: m?.title ?? null,
        notice_type: m?.notice_type ?? null,
        archived: m?.archived ?? false,
        detected_date: r.detected_date,
        department: r.department,
        sub_tier: r.sub_tier ?? null,
        office: r.office ?? null,
        naics_code: r.naics_code,
        changed_fields: safeJson(r.changed_fields) ?? [],
        old_values: safeJson(r.old_values) ?? {},
        new_values: safeJson(r.new_values) ?? {},
        has_description_diff: includeDiffs ? Boolean(r.description_diff) : Boolean(r._has_diff),
        description_diff: includeDiffs ? (r.description_diff ?? null) : null,
      };
    }),
  };
}

const ALLOWED_FILTER_KEYS = new Set([
  "keywords", "notice_types", "naics_codes", "psc_codes", "set_aside_codes",
  "agency", "office_state", "place_of_performance_state", "posted_from", "posted_to",
  "deadline_from", "deadline_to", "date_from", "date_to", "open_only", "closed_only", "sort", "offset",
]);
const ALLOWED_PRESETS = new Set(["all", "open-rfps", "closed-rfi", "ja", "awards", "edits", "custom"]);

export interface ExplorerMetrics {
  writeDataPoint(event?: {blobs?: string[]; doubles?: number[]; indexes?: string[]}): void;
}

function recordExplorerMetric(
  metrics: ExplorerMetrics | undefined,
  endpoint: string,
  sp: URLSearchParams,
  cache: "hit" | "miss" | "",
  status: number,
  ms: number,
): void {
  if (!metrics) return;
  const src = sp.get("src") === "card" ? "card" : "explorer";
  const rawScope = (sp.get("scope") ?? "both").toLowerCase();
  const scope = rawScope === "active" || rawScope === "archived" ? rawScope : "both";
  const usedFilters: string[] = [];
  for (const [k, v] of sp.entries()) {
    if (ALLOWED_FILTER_KEYS.has(k) && v.trim() !== "") usedFilters.push(k);
  }
  const filtersCsv = [...new Set(usedFilters)].sort().join(",");
  const rawPreset = (sp.get("preset") ?? "").toLowerCase();
  const preset = ALLOWED_PRESETS.has(rawPreset) ? rawPreset : "";
  try {
    metrics.writeDataPoint({
      indexes: ["explorer"],
      blobs: [endpoint, src, scope, cache, filtersCsv, preset],
      doubles: [ms, status],
    });
  } catch { /* never break responses on metrics */ }
}

/** Notice page: a live notice on or past its archive date (US Eastern) shows as archived (get_opportunity's note says why). */
function markArchivedOnSamNotice(res: Row, now: Date): Row {
  const marked = markArchivedOnSam(res, now);
  if (marked === res) return res;
  const {_archived: _a, ...rest} = marked;
  return {...rest, archived: true};
}

/** Non-blocking single-notice lookup used if getOpportunity pauses on a nightly history load marker. */
async function readNoticeDirect(db: Database, historyDbs: Database[], noticeId: string): Promise<Row> {
  const id = noticeId.toLowerCase();
  const [actRes, fdRes] = await Promise.all([
    db.prepare("SELECT * FROM opportunities WHERE notice_id = ? LIMIT 1").bind(id).all<Row>(),
    db.prepare("SELECT value FROM load_status WHERE key = 'file_date' LIMIT 1").bind().all<{value: string}>().catch(() => ({results: [] as {value: string}[]})),
  ]);
  let fileDate: string | null = null;
  if (fdRes.results?.[0]?.value) {
    try { fileDate = JSON.parse(fdRes.results[0].value); } catch { fileDate = fdRes.results[0].value; }
  }
  let row = actRes.results?.[0];
  let isArchived = false;
  if (!row && historyDbs.length > 0) {
    const settled = await Promise.allSettled(
      historyDbs.map(hdb => hdb.prepare("SELECT * FROM archived_opportunities WHERE notice_id = ? LIMIT 1").bind(id).all<Row>()),
    );
    let firstRejection: unknown = undefined;
    for (const res of settled) {
      if (res.status === "fulfilled" && res.value.results?.[0]) {
        row = res.value.results[0];
        isArchived = true;
        break;
      }
      if (res.status === "rejected" && firstRejection === undefined) {
        firstRejection = res.reason;
      }
    }
    if (!row && firstRejection !== undefined) throw firstRejection;
  }
  if (!row) return {found: false};
  const contact = (prefix: string) => {
    const c = {title: row[`${prefix}_title`], name: row[`${prefix}_name`], email: row[`${prefix}_email`], phone: row[`${prefix}_phone`], fax: row[`${prefix}_fax`]};
    return Object.values(c).some(v => v) ? c : undefined;
  };
  return {
    found: true,
    ...(isArchived ? {archived: true, archived_on: row.archived_on} : {}),
    data_as_of: fileDate,
    notice_id: row.notice_id,
    title: row.title,
    solicitation_number: row.solicitation_number,
    notice_type: row.notice_type,
    posted_at: row.posted_at,
    response_deadline: row.response_deadline,
    ...(row.archive_date ? {archive_date: row.archive_date} : {}),
    agency: {
      department: row.department, sub_tier: row.sub_tier, office: row.office,
      office_location: {city: row.office_city, state: row.office_state, zip: row.office_zip, country: row.office_country},
    },
    naics_code: row.naics_code,
    psc_code: row.psc_code,
    set_aside: row.set_aside_code ? {code: row.set_aside_code, name: row.set_aside} : null,
    place_of_performance: (row.pop_city || row.pop_state || row.pop_country)
      ? {city: row.pop_city, state: row.pop_state, country: row.pop_country}
      : null,
    award: (row.award_number || row.awardee || row.award_amount != null)
      ? {number: row.award_number, date: row.award_date, amount: row.award_amount, awardee: row.awardee}
      : null,
    contacts: [contact("primary_contact"), contact("secondary_contact")].filter(Boolean),
    description: row.description,
    links: {sam_gov: `https://sam.gov/opp/${row.notice_id}/view`, additional_info: row.additional_info_link},
    related_notices: [],
  };
}

const MONTH_SHORT = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

function escXml(s: string): string {
  return s.replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;"}[c] ?? c));
}

function fmtCompact(n: number): string {
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(2).replace(/\.?0+$/, "") + "M";
  if (n >= 1_000) return (n / 1_000).toFixed(1).replace(/\.0$/, "") + "K";
  return n.toLocaleString("en-US");
}

function renderExplorerCardSvg(ov: Awaited<ReturnType<typeof handleOverview>>): string {
  const liveLatest = Number(ov.totals?.active || ov.status?.active_latest_versions || 0);
  const liveVersions = Number(ov.status?.active_notices || liveLatest);
  const histLatest = Number(ov.totals?.archived || ov.status?.history?.archived_latest_versions || 0);
  const histVersions = Number(ov.status?.history?.archived_notices || histLatest);
  const tl = Array.isArray(ov.timeline) && ov.timeline.length > 0 ? ov.timeline : [];

  const firstYear = tl[0]?.value?.slice(0, 4) ?? "2021";
  const lastYm = tl[tl.length - 1]?.value ?? "2026-12";
  const lastYear = lastYm.slice(0, 4);
  const lastMonthIdx = Math.max(0, Math.min(11, (Number(lastYm.slice(5, 7)) || 12) - 1));
  const lastMonthName = MONTH_SHORT[lastMonthIdx];

  const cL = 28;
  const cR = 532;
  const cW = cR - cL;
  const baseY = 250;
  const maxH = 56;
  const count = Math.max(1, tl.length);
  const mx = Math.max(1, ...tl.map(m => (m.active || 0) + (m.archived || 0)));
  const step = cW / count;
  const bw = step * 0.72;

  const bars: string[] = [
    `<line x1="${cL}" y1="${baseY}" x2="${cR}" y2="${baseY}" stroke="#dbe4de" stroke-width="1"/>`,
  ];
  tl.forEach((m, i) => {
    const x = cL + i * step + (step - bw) / 2;
    const ar = m.archived || 0;
    const ac = m.active || 0;
    const arH = ar > 0 ? Math.max(1.2, (ar / mx) * maxH) : 0;
    const rawAcH = (ac / mx) * maxH;
    const acH = ac > 0 ? (ar > 0 ? (rawAcH >= 0.9 ? rawAcH : 0) : Math.max(1.4, rawAcH)) : 0;
    const arY = baseY - arH;
    if (arH > 0) {
      bars.push(`<rect x="${x.toFixed(2)}" y="${arY.toFixed(2)}" width="${bw.toFixed(2)}" height="${arH.toFixed(2)}" rx="1.1" fill="#c68b38"/>`);
    }
    if (acH > 0) {
      bars.push(`<rect x="${x.toFixed(2)}" y="${(arY - acH).toFixed(2)}" width="${bw.toFixed(2)}" height="${acH.toFixed(2)}" rx="1.1" fill="#007a59"/>`);
    }
    if (m.value.endsWith("-01")) {
      bars.push(`<text x="${x.toFixed(1)}" y="262" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="8.5" font-weight="600" fill="#526961">${escXml(m.value.slice(0, 4))}</text>`);
    } else if (i === tl.length - 1) {
      bars.push(`<text x="${cR - 1}" y="262" text-anchor="end" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="8.5" font-weight="600" fill="#007a59">${escXml(lastMonthName)}</text>`);
    }
  });

  const pills: [number, number, string][] = [
    [28, 126, "Open Solicitations"],
    [160, 142, "Closed Sources Sought"],
    [308, 114, "Sole-Source J&As"],
    [428, 88, "Silent Edits"],
  ];
  const pillSvg = pills.map(([px, pw, label]) =>
    `<rect x="${px}" y="271" width="${pw}" height="20" rx="10" fill="#f1f5f1" stroke="#dbe4de" stroke-width="1"/>` +
    `<text x="${(px + pw / 2).toFixed(1)}" y="284.5" text-anchor="middle" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="9.2" font-weight="500" fill="#2c4a3f">${escXml(label)}</text>`
  ).join("");

  return `<svg xmlns="http://www.w3.org/2000/svg" width="560" height="352" viewBox="0 0 560 352" role="img" aria-label="SAM.gov Explorer interactive dashboard: ${liveLatest.toLocaleString("en-US")} live notices and ${histLatest.toLocaleString("en-US")} archived notices across 6 years">
  <defs>
    <clipPath id="sLive"><rect x="28" y="114" width="246" height="52" rx="6"/></clipPath>
    <clipPath id="sHist"><rect x="286" y="114" width="246" height="52" rx="6"/></clipPath>
  </defs>
  <rect x="0.75" y="0.75" width="558.5" height="350.5" rx="8" fill="#e8f4ec" stroke="#b7d7c4" stroke-width="1.5"/>
  <rect x="16" y="14" width="160" height="21" rx="4" fill="#007a59"/>
  <text x="96" y="28" text-anchor="middle" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="9.6" font-weight="600" letter-spacing="0.8" fill="#ffffff">INTERACTIVE DASHBOARD</text>
  <text x="544" y="28" text-anchor="end" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="9.8" font-weight="600" letter-spacing="0.8" fill="#007a59">BOOKMARK · NO LOGIN</text>

  <text x="16" y="55" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif" font-size="18.5" font-weight="700" letter-spacing="-0.35" fill="#172f2a">SAM.gov Explorer</text>
  <text x="544" y="54" text-anchor="end" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="10" font-weight="500" fill="#456358">Updated nightly · checked every 2h</text>

  <text x="16" y="74" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif" font-size="12.4" fill="#425850">Search live SAM.gov notices alongside 6 years of archived solicitations, closed</text>
  <text x="16" y="91" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif" font-size="12.4" fill="#425850">Sources Sought, sole-source J&amp;As, and daily silent edits in your browser.</text>

  <rect x="16" y="103" width="528" height="198" rx="8" fill="#fcfdfb" stroke="#c3dccb" stroke-width="1"/>

  <rect x="28" y="114" width="246" height="52" rx="6" fill="#ffffff" stroke="#dbe4de" stroke-width="1"/>
  <rect x="28" y="114" width="246" height="3" fill="#007a59" clip-path="url(#sLive)"/>
  <text x="39" y="130" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="8.8" font-weight="600" letter-spacing="0.55" fill="#007a59">PRESENT · LIVE ON SAM.GOV</text>
  <text x="39" y="155" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif" font-size="19" font-weight="700" letter-spacing="-0.4" fill="#172f2a">${liveLatest.toLocaleString("en-US")}</text>
  <text x="263" y="154" text-anchor="end" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="9.5" fill="#526961">${escXml(fmtCompact(liveVersions))} versions</text>

  <rect x="286" y="114" width="246" height="52" rx="6" fill="#ffffff" stroke="#dbe4de" stroke-width="1"/>
  <rect x="286" y="114" width="246" height="3" fill="#c68b38" clip-path="url(#sHist)"/>
  <text x="297" y="130" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="8.8" font-weight="600" letter-spacing="0.55" fill="#94601b">HISTORICAL · 6-YEAR ARCHIVE</text>
  <text x="297" y="155" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif" font-size="19" font-weight="700" letter-spacing="-0.4" fill="#172f2a">${histLatest.toLocaleString("en-US")}</text>
  <text x="521" y="154" text-anchor="end" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="9.5" fill="#526961">${escXml(fmtCompact(histVersions))} versions</text>

  <text x="28" y="183" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif" font-size="10.5" font-weight="600" fill="#28443b">${tl.length || 72}-Month Posting Volume (${escXml(firstYear)}–${escXml(lastYear)})</text>
  <rect x="430" y="174.5" width="8.5" height="8.5" rx="2" fill="#007a59"/>
  <text x="442" y="182.5" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="9.3" fill="#526961">Live</text>
  <rect x="473" y="174.5" width="8.5" height="8.5" rx="2" fill="#c68b38"/>
  <text x="485" y="182.5" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="9.3" fill="#526961">Archived</text>

  ${bars.join("\n  ")}
  ${pillSvg}

  <rect x="16" y="312" width="186" height="27" rx="6" fill="#007a59"/>
  <text x="109" y="329.5" text-anchor="middle" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif" font-size="12.4" font-weight="600" fill="#ffffff">Open SAM.gov Explorer →</text>
  <text x="544" y="329.5" text-anchor="end" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="11" font-weight="600" fill="#0c5e47">1102tools.com/sam-explorer ↗</text>
</svg>`;
}

export async function handleExplorerApi(
  request: Request,
  url: URL,
  db: Database,
  historyDbs: Database[],
  stamp: string | null,
  release: string,
  answerCache?: {match(key: Request): Promise<Response | undefined>; put(key: Request, response: Response): Promise<void>},
  rawMetrics?: ExplorerMetrics,
  waitUntil?: (promise: Promise<unknown>) => void,
  attachmentsR2?: AttachmentsBucket,
  monitorSecret?: string,
  onCacheMiss?: () => Promise<Response | null>,
): Promise<Response> {
  const metrics = isAuthenticatedMonitor(request.headers, {MONITOR_SECRET: monitorSecret}) ? undefined : rawMetrics;
  const started = Date.now();
  if (request.method === "OPTIONS") {
    return new Response(null, {status: 204, headers: explorerCorsHeaders(request)});
  }
  const endpoint = url.pathname.replace(/^\/api\/explorer\/?/, "");
  const isCardSvg = endpoint === "card.svg";
  const isExportCsv = endpoint === "export.csv";
  const isExportMd = endpoint === "export.md";
  const isExport = isExportCsv || isExportMd;
  if (request.method !== "GET" && !(isCardSvg && request.method === "HEAD")) {
    return jsonResponse({error: "Method not allowed."}, request, 405);
  }

  if (endpoint === "warm") {
    const edgeDefaultCache = (globalThis as {caches?: {default?: {match(k: Request): Promise<Response | undefined>; put(k: Request, r: Response): Promise<void>}}}).caches?.default;
    const warmCache = answerCache ?? edgeDefaultCache;
    const warmKey = new Request(`https://explorer-cache.sam.1102tools.com/warm-v1/${release}`);
    if (warmCache) {
      const hit = await warmCache.match(warmKey).catch(() => undefined);
      if (hit) {
        return jsonResponse({warmed: true, shards: historyDbs.length, cache: "hit"}, request, 200, {
          "Cache-Control": "public, max-age=600",
          "X-1102tools-Cache": "hit",
        });
      }
    }
    await Promise.allSettled(
      historyDbs.map(hdb =>
        hdb.prepare("SELECT notice_id FROM archived_opportunities INDEXED BY arch_latest_posted WHERE is_latest = 1 LIMIT 1").bind().all()
      )
    );
    const body = JSON.stringify({warmed: true, shards: historyDbs.length});
    if (warmCache) {
      const putPromise = warmCache.put(warmKey, new Response(body, {
        headers: {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "public, max-age=600"},
      })).catch(() => {});
      if (waitUntil) waitUntil(putPromise);
      else await putPromise;
    }
    return new Response(body, {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "public, max-age=600",
        "X-1102tools-Cache": "miss",
        ...explorerCorsHeaders(request),
      },
    });
  }

  if (endpoint === "attachments-status") {
    if (onCacheMiss) {const limited = await onCacheMiss(); if (limited) return limited;}
    if (!attachmentsR2) {
      return jsonResponse({available: false, error: "Attachments bucket not configured."}, request, 200);
    }
    try {
      const obj = await attachmentsR2.get("_status.json");
      if (!obj || !obj.body) {
        return jsonResponse({available: false, error: "No attachment sync heartbeat found."}, request, 200);
      }
      const raw = await new Response(obj.body).text();
      const parsed = JSON.parse(raw);
      return new Response(request.method === "HEAD" ? null : JSON.stringify({available: true, ...parsed}), {
        status: 200,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": "public, max-age=60, stale-while-revalidate=120",
          ...explorerCorsHeaders(request),
        },
      });
    } catch {
      return jsonResponse({available: false, error: "Failed to read attachment sync heartbeat."}, request, 503);
    }
  }

  if (endpoint.startsWith("attachments/")) {
    let rawNoticeId: string;
    try {
      rawNoticeId = decodeURIComponent(endpoint.slice("attachments/".length)).trim();
    } catch {
      recordExplorerMetric(metrics, "attachments", url.searchParams, "", 400, Date.now() - started);
      return jsonResponse({error: "Malformed percent-encoding in notice_id."}, request, 400);
    }
    if (!NOTICE_ID_RE.test(rawNoticeId)) {
      recordExplorerMetric(metrics, "attachments", url.searchParams, "", 400, Date.now() - started);
      return jsonResponse({error: "notice_id must be a 32-character hex ID."}, request, 400);
    }
    const noticeId = rawNoticeId.toLowerCase();
    const fileParam = url.searchParams.get("file")?.trim();
    const allParam = url.searchParams.get("all")?.trim();
    const wantAll = allParam === "1" || allParam === "true";

    let offset: number | undefined;
    let maxChars: number | undefined;
    let pageStart: number | undefined;
    let pageEnd: number | undefined;
    try {
      if (url.searchParams.has("offset")) offset = parseIntParam(url.searchParams.get("offset"), "offset", 0, 0, 10_000_000);
      if (url.searchParams.has("max_chars")) maxChars = parseIntParam(url.searchParams.get("max_chars"), "max_chars", MAX_EXPLORER_SINGLE_FILE_CHARS, 100, MAX_EXPLORER_SINGLE_FILE_CHARS);
      if (url.searchParams.has("page_start")) pageStart = parseIntParam(url.searchParams.get("page_start"), "page_start", 1, 1, 100_000);
      if (url.searchParams.has("page_end")) pageEnd = parseIntParam(url.searchParams.get("page_end"), "page_end", 100_000, 1, 100_000);
      if (pageStart !== undefined && pageEnd !== undefined && pageStart > pageEnd) {
        throw new ToolError("page_start must be less than or equal to page_end.");
      }
    } catch (err) {
      if (err instanceof ToolError) {
        recordExplorerMetric(metrics, "attachments", url.searchParams, "", 400, Date.now() - started);
        return jsonResponse({error: err.message}, request, 400);
      }
      throw err;
    }

    const edgeDefaultCache = (globalThis as {caches?: {default?: {match(k: Request): Promise<Response | undefined>; put(k: Request, r: Response): Promise<void>}}}).caches?.default;
    const attCache = answerCache ?? edgeDefaultCache;
    const useEdgeMemCache = Boolean(edgeDefaultCache) && !answerCache;
    const browserCacheControl = "public, max-age=300, stale-while-revalidate=600";
    const ifNoneMatch = request.headers.get("If-None-Match");

    let attCacheKey: Request | undefined;
    if (attCache) {
      const normalizedAttParams = {
        file: fileParam ?? null,
        all: wantAll,
        offset: offset ?? null,
        max_chars: maxChars ?? null,
        page_start: pageStart ?? null,
        page_end: pageEnd ?? null,
      };
      const digest = await crypto.subtle.digest(
        "SHA-256",
        new TextEncoder().encode(JSON.stringify(["explorer-att-v1", release, noticeId, normalizedAttParams])),
      );
      const hex = [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
      attCacheKey = new Request(`https://explorer-cache.sam.1102tools.com/att/${hex}`);
      const hit = await attCache.match(attCacheKey).catch(() => undefined);
      if (hit) {
        const etag = hit.headers.get("ETag") ?? undefined;
        const baseHeaders: Record<string, string> = {
          "Cache-Control": browserCacheControl,
          "X-1102tools-Cache": "hit",
          ...(etag ? {ETag: etag} : {}),
          ...explorerCorsHeaders(request),
        };
        if (etag && ifNoneMatch && ifNoneMatch.split(",").map(s => s.trim()).includes(etag)) {
          recordExplorerMetric(metrics, "attachments", url.searchParams, "hit", 304, Date.now() - started);
          return new Response(null, {status: 304, headers: baseHeaders});
        }
        const text = await hit.text();
        recordExplorerMetric(metrics, "attachments", url.searchParams, "hit", 200, Date.now() - started);
        return new Response(request.method === "HEAD" ? null : text, {
          status: 200,
          headers: {
            "Content-Type": "application/json; charset=utf-8",
            ...baseHeaders,
          },
        });
      }
    }
    if (onCacheMiss) {const limited = await onCacheMiss(); if (limited) return limited;}

    const respondCached = async (payload: unknown, edgeTtlSeconds: number, etagStamp: string): Promise<Response> => {
      const body = JSON.stringify(payload);
      const etag = `W/"${noticeId.slice(0, 8)}-${etagStamp}-${body.length}"`;
      if (attCache && attCacheKey) {
        const putPromise = attCache.put(
          attCacheKey,
          new Response(body, {
            headers: {
              "Content-Type": "application/json; charset=utf-8",
              "Cache-Control": `public, max-age=${edgeTtlSeconds}`,
              ETag: etag,
            },
          }),
        ).catch(() => {});
        if (waitUntil) waitUntil(putPromise);
        else await putPromise;
      }
      const baseHeaders: Record<string, string> = {
        "Cache-Control": browserCacheControl,
        ETag: etag,
        "X-1102tools-Cache": "miss",
        ...explorerCorsHeaders(request),
      };
      if (ifNoneMatch && ifNoneMatch.split(",").map(s => s.trim()).includes(etag)) {
        recordExplorerMetric(metrics, "attachments", url.searchParams, "miss", 304, Date.now() - started);
        return new Response(null, {status: 304, headers: baseHeaders});
      }
      recordExplorerMetric(metrics, "attachments", url.searchParams, "miss", 200, Date.now() - started);
      return new Response(request.method === "HEAD" ? null : body, {
        status: 200,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          ...baseHeaders,
        },
      });
    };

    let bundle: RawAttachmentBundle | null;
    try {
      bundle = await fetchAttachmentBundle(attachmentsR2, noticeId, {useMemCache: useEdgeMemCache, throwOnError: true});
    } catch {
      recordExplorerMetric(metrics, "attachments", url.searchParams, "miss", 503, Date.now() - started);
      return new Response(
        JSON.stringify({error: "Extracted attachments are temporarily unavailable. Try again in a moment."}),
        {
          status: 503,
          headers: {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            ...explorerCorsHeaders(request),
          },
        },
      );
    }
    if (!bundle) {
      return respondCached(
        {
          available: false,
          notice_id: noticeId,
          total_files: 0,
          extracted_at: null,
          files: [],
          skipped: [],
        },
        300,
        "none",
      );
    }

    const etagStamp = (bundle.extracted_at ?? "ok").replace(/[^A-Za-z0-9]/g, "").slice(0, 16) || "ok";

    if (fileParam) {
      let slice = /^\d+$/.test(fileParam)
        ? extractAttachmentFileSlice(bundle, {index: Number(fileParam)}, {offset, maxChars: maxChars ?? MAX_EXPLORER_SINGLE_FILE_CHARS, pageStart, pageEnd})
        : null;
      if (!slice) {
        slice = extractAttachmentFileSlice(bundle, {filename: fileParam}, {offset, maxChars: maxChars ?? MAX_EXPLORER_SINGLE_FILE_CHARS, pageStart, pageEnd});
      }
      if (!slice) {
        recordExplorerMetric(metrics, "attachments", url.searchParams, "miss", 404, Date.now() - started);
        return jsonResponse(
          {
            available: true,
            error: "Attachment file not found.",
            notice_id: noticeId,
            total_files: Array.isArray(bundle.files) ? bundle.files.length : 0,
          },
          request,
          404,
          {"Cache-Control": "public, max-age=60"},
        );
      }
      return respondCached(
        {
          available: true,
          notice_id: (bundle.notice_id || noticeId).toLowerCase(),
          extracted_at: bundle.extracted_at ?? null,
          file: slice,
        },
        600,
        `${etagStamp}-f${slice.index}`,
      );
    }

    if (wantAll) {
      return respondCached(buildAttachmentAllFiles(bundle, noticeId), 600, `${etagStamp}-all`);
    }

    return respondCached(buildAttachmentManifest(bundle, noticeId), 600, `${etagStamp}-m`);
  }

  if (!["overview", "search", "notice", "changes", "card.svg", "export.csv", "export.md"].includes(endpoint)) {
    return jsonResponse({error: "Not found."}, request, 404);
  }

  const svgHeaders: Record<string, string> = {
    "Content-Type": "image/svg+xml; charset=utf-8",
    "Cache-Control": "public, max-age=1800, s-maxage=3600",
    "Cross-Origin-Resource-Policy": "cross-origin",
    "Access-Control-Allow-Origin": "*",
    "X-Content-Type-Options": "nosniff",
  };
  const csvExposeHeaders = "Content-Disposition, X-1102tools-Total-Matches, X-1102tools-Exported-Rows, X-1102tools-Export-Capped, X-1102tools-Cache, X-1102tools-Archive-Degraded";

  // Validate query parameters up front so malformed requests return 400 immediately without consulting cache or D1.
  try {
    if (endpoint === "overview") {
      parseFilters(url.searchParams);
    } else if (endpoint === "search") {
      parseFilters(url.searchParams);
      const rs = url.searchParams.get("sort")?.trim();
      if (rs && !["deadline", "newest", "relevance"].includes(rs.toLowerCase())) {
        throw new ToolError('sort must be "deadline", "newest", or "relevance".');
      }
      parseIntParam(url.searchParams.get("limit"), "limit", 25, 1, 50);
      parseIntParam(url.searchParams.get("offset"), "offset", 0, 0, MAX_SEARCH_WINDOW - 1);
    } else if (isExport) {
      parseFilters(url.searchParams);
      const rs = url.searchParams.get("sort")?.trim();
      if (rs && !["deadline", "newest", "relevance"].includes(rs.toLowerCase())) {
        throw new ToolError('sort must be "deadline", "newest", or "relevance".');
      }
      parseIntParam(url.searchParams.get("limit"), "limit", MAX_SEARCH_WINDOW, 1, MAX_SEARCH_WINDOW);
    } else if (endpoint === "changes") {
      parseIntParam(url.searchParams.get("limit"), "limit", 25, 1, 50);
      parseIntParam(url.searchParams.get("offset"), "offset", 0, 0, MAX_SEARCH_WINDOW - 1);
      parseList(url.searchParams.get("naics_codes"), "naics_codes", undefined, /^\d{2,6}$/, "a 2- to 6-digit NAICS code");
      const df = parseDateParam(url.searchParams.get("date_from"), "date_from");
      const dt = parseDateParam(url.searchParams.get("date_to"), "date_to");
      if (df && dt && df > dt) throw new ToolError("date_from must be on or before date_to.");
    } else if (endpoint === "notice") {
      const noticeId = url.searchParams.get("notice_id")?.trim();
      const sol = url.searchParams.get("solicitation_number")?.trim();
      if (!noticeId && !sol) throw new ToolError("Provide notice_id or solicitation_number.");
      if (noticeId && !NOTICE_ID_RE.test(noticeId)) throw new ToolError("notice_id must be a 32-character hex ID.");
    }
  } catch (err) {
    if (err instanceof ToolError) {
      recordExplorerMetric(metrics, endpoint, url.searchParams, "", 400, Date.now() - started);
      return jsonResponse({error: err.message}, request, 400);
    }
    throw err;
  }

  // Edge cache keyed on normalized query string + release + loadStamp + 5-min UTC deadline bucket (or 1-hour bucket for card.svg)
  const sortedParams = [...url.searchParams.entries()]
    .filter(([k]) => k !== "src" && k !== "preset")
    .sort((a, b) => a[0].localeCompare(b[0]) || a[1].localeCompare(b[1]));
  const edgeDefaultCache = (globalThis as {caches?: {default?: {match(k: Request): Promise<Response | undefined>; put(k: Request, r: Response): Promise<void>}}}).caches?.default;
  const cache = answerCache ?? edgeDefaultCache;
  const useEdgeMemCache = Boolean(edgeDefaultCache) && !answerCache;
  const memStampKey = useEdgeMemCache && stamp ? `${release}:${stamp}` : null;
  const jsonBrowserCacheControl = stamp !== null
    ? "public, max-age=60, stale-while-revalidate=240"
    : "public, max-age=0, must-revalidate";
  const isTimeSensitiveOverview = endpoint === "overview" && (url.searchParams.get("open_only") === "true" || url.searchParams.get("closed_only") === "true");
  const timeBucket = endpoint === "card.svg" || endpoint === "notice"
    ? Math.floor(Date.now() / 3_600_000)
    : endpoint === "overview" && !isTimeSensitiveOverview
      ? Math.floor(Date.now() / 900_000)
      : Math.floor(Date.now() / 300_000);
  const cacheStamp = `${stamp ?? `refresh-${Math.floor(Date.now() / 60_000)}`}@${timeBucket}`;
  const cacheTtl = stamp !== null
    ? (endpoint === "card.svg" || endpoint === "notice" ? 3600 : endpoint === "overview" && !isTimeSensitiveOverview ? 900 : 300)
    : 60;
  let cacheKey: Request | undefined;
  // Never read or populate edge cache while stamp is null (active refresh or load-stamp failure).
  if (cache && stamp !== null) {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(["explorer-v12-6yr", release, cacheStamp, endpoint, sortedParams])));
    const hex = [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
    cacheKey = new Request(`https://explorer-cache.sam.1102tools.com/${hex}`);
    const saved = await cache.match(cacheKey).catch(() => undefined);
    // An answer saved before the archive went down still counts archived notices, beside a page that says it shows
    // live notices only. While the archive is down, answer fresh instead.
    const countsArchive = (endpoint === "overview" || endpoint === "search" || isExport) && historyDbs.length > 0
      && (url.searchParams.get("scope")?.trim().toLowerCase() || "both") !== "active";
    const hit = saved && countsArchive && !await archiveUp(historyDbs[0], memStampKey !== null) ? undefined : saved;
    if (hit) {
      // CSV: read bytes, not text(), which drops the UTF-8 byte-order mark Excel needs.
      const text = isExportCsv ? new Uint8Array(await hit.arrayBuffer()) : await hit.text();
      recordExplorerMetric(metrics, endpoint, url.searchParams, "hit", 200, Date.now() - started);
      if (isCardSvg) {
        return new Response(request.method === "HEAD" ? null : text, {
          status: 200,
          headers: {...svgHeaders, "X-1102tools-Cache": "hit"},
        });
      }
      if (isExport) {
        return new Response(text, {
          status: 200,
          headers: {
            "Content-Type": isExportCsv ? "text/csv; charset=utf-8" : "text/markdown; charset=utf-8",
            "Content-Disposition": hit.headers.get("Content-Disposition") ?? `attachment; filename="sam-explorer.${isExportCsv ? "csv" : "md"}"`,
            "Cache-Control": "public, max-age=0, must-revalidate",
            "Access-Control-Expose-Headers": csvExposeHeaders,
            "X-1102tools-Total-Matches": hit.headers.get("X-1102tools-Total-Matches") ?? "0",
            "X-1102tools-Exported-Rows": hit.headers.get("X-1102tools-Exported-Rows") ?? "0",
            "X-1102tools-Export-Capped": hit.headers.get("X-1102tools-Export-Capped") ?? "0",
            "X-1102tools-Cache": "hit",
            ...explorerCorsHeaders(request),
          },
        });
      }
      return new Response(text, {
        status: 200,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": jsonBrowserCacheControl,
          "X-1102tools-Cache": "hit",
          ...explorerCorsHeaders(request),
        },
      });
    }
  }
  if (onCacheMiss) {const limited = await onCacheMiss(); if (limited) return limited;}

  const now = new Date();
  const runEndpoint = async (): Promise<unknown> => {
    if (endpoint === "overview") {
      return handleOverview(db, historyDbs, url.searchParams, now, memStampKey);
    }
    if (endpoint === "card.svg") {
      return handleOverview(db, historyDbs, new URLSearchParams("scope=both"), now, memStampKey, false);
    }
    if (endpoint === "search") {
      return handleSearch(db, historyDbs, url.searchParams, now, memStampKey);
    }
    if (isExportCsv) {
      return handleExportCsv(db, historyDbs, url.searchParams, now, memStampKey);
    }
    if (isExportMd) {
      return handleExportMd(db, historyDbs, url.searchParams, now, memStampKey);
    }
    if (endpoint === "notice") {
      const noticeId = url.searchParams.get("notice_id")?.trim();
      const sol = url.searchParams.get("solicitation_number")?.trim();
      if (!noticeId && !sol) throw new ToolError("Provide notice_id or solicitation_number.");
      if (noticeId && !NOTICE_ID_RE.test(noticeId)) throw new ToolError("notice_id must be a 32-character hex ID.");
      const lookupArgs = noticeId ? {notice_id: noticeId} : {solicitation_number: sol};
      try {
        const res = trimChangeHistory(await getOpportunity(db, lookupArgs, now, historyDbs[0], historyDbs[1]) as Row);
        if (attachmentsR2 && Array.isArray(res.notes)) {
          res.notes = res.notes.filter((n: unknown) => n !== "Attachments and amendment documents are not included; open the sam.gov link for them.");
        }
        return res.found ? markArchivedOnSamNotice(res, now) : res;
      } catch (e) {
        if (noticeId && e instanceof ToolError && /refreshing/i.test(e.message)) {
          const direct = await readNoticeDirect(db, historyDbs, noticeId);
          return direct.found ? markArchivedOnSamNotice(direct, now) : direct;
        }
        throw e;
      }
    }
    return handleChanges(db, historyDbs[0], url.searchParams);
  };

  const executeWithRetry = (): Promise<unknown> =>
    // At most one retry on transient D1/origin network errors; never retry ToolError,
    // deterministic 4xx, 503 Origin busy, 504 timeouts, or D1 overload (7429) bursts.
    runEndpoint().catch(async err => {
      if (err instanceof ToolError) throw err;
      if (err instanceof HistoryOriginError && (err.status === 504 || err.status === 503 || (err.status !== undefined && err.status >= 400 && err.status < 500))) {
        throw err;
      }
      const msg = err instanceof Error ? err.message : String(err);
      if (/7429|overloaded|10 second/i.test(msg)) throw err;
      await new Promise(resolve => setTimeout(resolve, 200));
      return runEndpoint();
    });

  // Each request runs its own queries. Sharing one request's promise with another (as this did until 2026-12-24)
  // fails in Workers: when the first visitor cancels, its context ends and everyone waiting on it gets an instant 503.
  let data: unknown;
  try {
    data = await executeWithRetry();
  } catch (err) {
    if (err instanceof ToolError) {
      recordExplorerMetric(metrics, endpoint, url.searchParams, "", 400, Date.now() - started);
      return jsonResponse({error: err.message}, request, 400);
    }
    const msg = err instanceof Error ? err.message : String(err);
    const cat = err instanceof HistoryOriginError
      ? err.category
      : (/timed? ?out|timeout/i.test(msg) ? "d1_timeout" : /D1_/.test(msg) ? "d1" : (err instanceof Error ? err.name : "unknown"));
    console.log(JSON.stringify({event: "explorer_failed", endpoint, error: cat}));
    recordExplorerMetric(metrics, endpoint, url.searchParams, "", 503, Date.now() - started);
    if (err instanceof HistoryOriginError) {
      return jsonResponse(
        {error: ARCHIVE_ONLY_UNAVAILABLE_ERROR, archive_degraded: true},
        request,
        503,
        {"Cache-Control": "no-store"},
      );
    }
    return jsonResponse({error: "SAM.gov data is temporarily unavailable. Try again in a minute."}, request, 503);
  }

  const csvPayload = isExportCsv ? (data as CsvExportPayload) : null;
  const mdPayload = isExportMd ? (data as MdExportPayload) : null;
  const exportPayload = csvPayload ?? mdPayload;
  const body = isCardSvg
    ? renderExplorerCardSvg(data as Awaited<ReturnType<typeof handleOverview>>)
    : csvPayload
      ? csvPayload.csv
      : mdPayload
        ? mdPayload.markdown
        : JSON.stringify(data);
  const exportMetaHeaders: Record<string, string> = exportPayload ? {
    "Content-Disposition": `attachment; filename="${exportPayload.filename}"`,
    "X-1102tools-Total-Matches": String(exportPayload.total),
    "X-1102tools-Exported-Rows": String(exportPayload.exportedRows),
    "X-1102tools-Export-Capped": exportPayload.total > exportPayload.exportedRows ? "1" : "0",
  } : {};
  const isDegradedNotice = endpoint === "notice" && Boolean(
    data && typeof data === "object" && !Array.isArray(data) &&
    Array.isArray((data as {notes?: unknown}).notes) &&
    (data as {notes: unknown[]}).notes.some(n => typeof n === "string" && /temporarily unavailable/i.test(n)),
  );
  const isArchiveDegraded = Boolean(
    (exportPayload && exportPayload.archiveDegraded) ||
    (data && typeof data === "object" && !Array.isArray(data) && (data as {archive_degraded?: unknown}).archive_degraded === true),
  );
  const canCache = !isDegradedNotice && !isArchiveDegraded && !((endpoint === "overview" || isCardSvg) && historyDbs.length > 0 && !(data as any)?.status?.history);
  if (cache && cacheKey && canCache) {
    const putPromise = cache.put(cacheKey, new Response(body, {
      headers: {
        "Content-Type": isCardSvg
          ? "image/svg+xml; charset=utf-8"
          : isExportCsv
            ? "text/csv; charset=utf-8"
            : isExportMd
              ? "text/markdown; charset=utf-8"
              : "application/json; charset=utf-8",
        "Cache-Control": `public, max-age=${cacheTtl}`,
        ...exportMetaHeaders,
      },
    })).catch(() => {});
    if (waitUntil) waitUntil(putPromise);
    else await putPromise;
  }

  recordExplorerMetric(metrics, endpoint, url.searchParams, "miss", 200, Date.now() - started);
  if (isCardSvg) {
    return new Response(request.method === "HEAD" ? null : body, {
      status: 200,
      headers: {
        ...svgHeaders,
        ...(isArchiveDegraded ? {"Cache-Control": "no-store"} : {}),
        "X-1102tools-Cache": "miss",
      },
    });
  }
  if (exportPayload) {
    return new Response(body, {
      status: 200,
      headers: {
        "Content-Type": isExportCsv ? "text/csv; charset=utf-8" : "text/markdown; charset=utf-8",
        "Cache-Control": isArchiveDegraded ? "no-store" : "public, max-age=0, must-revalidate",
        "Access-Control-Expose-Headers": csvExposeHeaders,
        ...exportMetaHeaders,
        ...(isArchiveDegraded ? {"X-1102tools-Archive-Degraded": "true"} : {}),
        "X-1102tools-Cache": "miss",
        ...explorerCorsHeaders(request),
      },
    });
  }
  return new Response(body, {
    status: 200,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": isArchiveDegraded ? "no-store" : jsonBrowserCacheControl,
      "X-1102tools-Cache": "miss",
      ...explorerCorsHeaders(request),
    },
  });
}
