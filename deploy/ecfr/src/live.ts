// Direct TypeScript fetch() handlers for the 5 live eCFR API tools and
// historical/raw_xml/fallback cases for the 8 copy tools, calling
// https://www.ecfr.gov/api/... directly from the Cloudflare Worker.
import SERVER from "../../../servers/ecfr-mcp/server.json" with {type: "json"};
import {ToolError, unknownToolMessage, validateArgs} from "./args.ts";
import {clauseList, lookupClauses} from "./batch.ts";
import {PAGE_CHARS, paginate, sizeOf} from "./assemble.ts";
import {truthy} from "./data.ts";
import {cleanQuery, closeMatches, definingBlock, find, key} from "./definitions.ts";
import {dumps, dumpsPython, group, parseJson, repr, str, type Py} from "./pyjson.ts";
import {cpLen, pyInt, strip} from "./text.ts";
import {
  COMMON_FAR_SECTIONS, TITLE_48_RESERVED_CHAPTERS, alternateNamed, checkCitedTitle, checkFarClauseTitle, checkTitle48Chapter,
  citedTitle, clamp, clampStrLen, coerceCfrStr, oneUnitTooLargeMessage, stripOrNone, title48Chapter, validateChapter,
  validateDate, validateTitle,
} from "./validate.ts";
import {parseXmlToText, unescapeHtml} from "./xml.ts";

export type FetchFn = (input: string | URL | Request, init?: RequestInit) => Promise<Response>;

const BASE_URL = "https://www.ecfr.gov";
const USER_AGENT = `ecfr-mcp/${SERVER.version as string}`;
const DEFAULT_TIMEOUT_MS = 25_000;
const ECFR_EARLIEST_DATE = "2017-01-01";
const SEARCH_MAX_PER_PAGE = 5000;
const SEARCH_MAX_TOTAL = 10000;
const SEARCH_ORDERS = new Set(["relevance", "newest_first", "oldest_first", "hierarchy", "citations"]);
const VERSION_PAGE = 1000;
const MAX_VERSION_PAGES = 25;
const CURRENT_CHECK_PARTS = 10;
const MAX_ONLY_CURRENT_SUBREQUESTS = 15;
const MAX_LIVE_XML_BYTES = 4_000_000;
const MAX_LIVE_JSON_BYTES = 16_000_000;
const DEFAULT_LIVE_MIN_INTERVAL_MS = 200;
const DEFAULT_COOLDOWN_SECONDS = 60;
const HANDSHAKE_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo";
const SERVER_INFO = {name: "ecfr", version: SERVER.version as string};

type Obj = Record<string, any>;

const safeDict = (value: unknown): Obj => (value !== null && typeof value === "object" && !Array.isArray(value) ? value as Obj : {});
const asList = (value: unknown): unknown[] => (value === null || value === undefined ? [] : Array.isArray(value) ? value : [value]);
const safeInt = (value: unknown, fallback: number | null = null): number | null => {
  if (value === null || value === undefined || value === "" || value === "null" || value === "None") return fallback;
  if (typeof value === "number") return Number.isFinite(value) ? Math.trunc(value) : fallback;
  if (typeof value === "bigint") return Number(value);
  if (typeof value === "string") {
    const n = pyInt(value);
    return n !== null ? Number(n) : fallback;
  }
  return fallback;
};

const cleanHeading = (name: unknown): unknown => (typeof name === "string" ? name.trim().replace(/\s+/g, " ") : name);

const HTML_MARK_RE = /<(?:!doctype|html)/i;
const HTML_PAGE_RE = /^(?:\ufeff)?\s*<(?:!doctype\s+html|html[\s>])/i;

function minutesText(seconds: number): string {
  const minutes = Math.max(1, Math.ceil(seconds / 60));
  return minutes === 1 ? "about 1 minute" : `about ${minutes} minutes`;
}

function parseRetryAfterSeconds(header: string | null, nowMs = Date.now()): number | null {
  if (!header) return null;
  const trimmed = header.trim();
  if (!trimmed) return null;
  const num = Number(trimmed);
  if (Number.isFinite(num) && num >= 0) return num;
  const parsedMs = Date.parse(trimmed);
  if (!Number.isNaN(parsedMs)) return Math.max(0, (parsedMs - nowMs) / 1000);
  return null;
}

function governmentUnavailableMessage(reason: string): string {
  return `The government's eCFR API isn't responding right now (${reason}). This is on the government's side; try again in a few minutes.`;
}

function governmentLimitedMessage(retryAfterSeconds: number | null = null): string {
  const wait = retryAfterSeconds !== null
    ? `Try again in ${minutesText(retryAfterSeconds)}.`
    : "Wait a few minutes before trying again.";
  return `The government's eCFR API is limiting requests right now. This is on the government's side. ${wait}`;
}

/** The government's side refused (401, 403, 405, 451, an HTML block page ...). The phrase
 * "refused this request" is what shared/edge.ts upstreamBlocked and callResult read. */
export const REFUSED_MESSAGE = "The government's eCFR API refused this request right now. "
  + "This is on the government's side; try again in a few minutes, or check ecfr.gov.";

const UNEXPECTED_MESSAGE = "Something went wrong reading eCFR's answer. "
  + "Try again; if it keeps happening, check ecfr.gov directly.";

/** eCFR's own short explanation from an error body: its JSON "error"/"message", or plain text; never HTML. */
function sourceDetail(body: string | null | undefined): string {
  if (!body || HTML_MARK_RE.test(body)) return "";
  let text = body;
  try {
    const parsed = JSON.parse(body);
    if (parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)) {
      const value = parsed.error ?? parsed.message ?? parsed.detail ?? parsed.errors;
      text = typeof value === "string" ? value
        : Array.isArray(value) ? value.filter(item => typeof item === "string").join("; ") : "";
    }
  } catch {
    // Not JSON: the text itself.
  }
  return text.replace(/\s+/g, " ").trim().slice(0, 300);
}

/** What was asked for, from the request: "section 52.999-99", "part 15" ... (null if unclear). */
function askedFor(params?: Record<string, string | string[]>): string | null {
  const one = (key: string) => {
    const value = params?.[key];
    return typeof value === "string" && value ? value : null;
  };
  const section = one("section"), appendix = one("appendix"), subpart = one("subpart"), part = one("part"), chapter = one("chapter");
  if (section) return `section ${section}`;
  if (appendix) return `appendix '${appendix}'`;
  if (subpart) return `subpart ${subpart}` + (part ? ` of part ${part}` : "");
  if (part) return `part ${part}`;
  if (chapter) return `chapter ${chapter}`;
  return null;
}

/** eCFR found nothing: say what, in which title and on which date, and what to check. */
function notFoundMessage(path: string, params?: Record<string, string | string[]>): string {
  const where = /\/(\d{4}-\d{2}-\d{2})\/title-(\d+)\./.exec(path);
  const what = askedFor(params);
  if (where && what && where[1] < ECFR_EARLIEST_DATE) {
    return `eCFR has no text for ${what} in Title ${where[2]} on ${where[1]}. Its history mostly starts at `
      + `${ECFR_EARLIEST_DATE}; get_version_history lists the dates it has.`;
  }
  if (where && what) {
    return `eCFR has no ${what} in Title ${where[2]} as of ${where[1]}. Check the number: read a paragraph cite `
      + "like 15.305(a)(2) from its section (15.305), and leave chapter out if you passed one. "
      + "get_version_history lists the dates a section existed.";
  }
  return "eCFR has nothing matching this request for the date asked. Check the identifiers and the date "
    + "(get_latest_date gives the newest date eCFR has), then try again.";
}

function formatError(status: number, body: string, path: string, params?: Record<string, string | string[]>,
  retryAfterSeconds: number | null = null): string {
  const detail = sourceDetail(body);
  const low = detail.toLowerCase();
  if (status === 404) return notFoundMessage(path, params);
  if (status === 400 || status === 422) {
    if (low.includes("section") && (low.includes("filter") || low.includes("not supported"))) {
      return "eCFR's structure lookup can't filter by section. Use part or subpart instead, "
        + "then walk the children to find sections.";
    }
    if (low.includes("per_page") || low.includes("9999")) {
      return `per_page is over eCFR's maximum of ${SEARCH_MAX_PER_PAGE}. Use a smaller value.`;
    }
    return `eCFR couldn't use this request${detail ? `: ${detail.replace(/\.$/, "")}.` : "."} Check the values, then try again.`;
  }
  if (status === 429) return governmentLimitedMessage(retryAfterSeconds);
  if (status >= 500 && status < 600) return governmentUnavailableMessage("it answered with an error");
  return REFUSED_MESSAGE;
}

class NotFoundError extends ToolError {}

/** A tool error caused by eCFR's answer, carrying eCFR's HTTP status for the
 * X-1102tools-Upstream-Status header (never in the text). */
class UpstreamError extends ToolError {
  readonly status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

function buildUrl(path: string, params?: Record<string, string | string[]>): string {
  const url = new URL(path, BASE_URL);
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (Array.isArray(value)) {
        for (const item of value) url.searchParams.append(key, item);
      } else {
        url.searchParams.set(key, value);
      }
    }
  }
  return url.toString();
}

export interface LiveGateOptions {
  minIntervalMs?: number;
  now?: () => number;
  sleep?: (ms: number) => Promise<void>;
}

interface LiveGate {
  minIntervalMs: number;
  now: () => number;
  sleep: (ms: number) => Promise<void>;
  cooldownUntil: number;
  lastRequestAt: number;
  queue: Promise<void>;
}

const liveGates = new WeakMap<FetchFn, LiveGate>();
const defaultSleep = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));

function getLiveGate(fetchFn: FetchFn): LiveGate {
  let gate = liveGates.get(fetchFn);
  if (!gate) {
    gate = {
      minIntervalMs: fetchFn === fetch ? DEFAULT_LIVE_MIN_INTERVAL_MS : 0,
      now: Date.now,
      sleep: defaultSleep,
      cooldownUntil: 0,
      lastRequestAt: 0,
      queue: Promise.resolve(),
    };
    liveGates.set(fetchFn, gate);
  }
  return gate;
}

/** Configure pacing/clock overrides for a fetch function (primarily for tests). */
export function configureLiveGate(fetchFn: FetchFn, options: LiveGateOptions): void {
  const gate = getLiveGate(fetchFn);
  if (options.minIntervalMs !== undefined) gate.minIntervalMs = options.minIntervalMs;
  if (options.now !== undefined) gate.now = options.now;
  if (options.sleep !== undefined) gate.sleep = options.sleep;
}

async function acquireLiveSlot(gate: LiveGate): Promise<void> {
  const now = gate.now();
  if (now < gate.cooldownUntil) {
    const remainingSec = Math.ceil((gate.cooldownUntil - now) / 1000);
    throw new ToolError(governmentLimitedMessage(remainingSec));
  }
  if (gate.minIntervalMs <= 0) return;
  const run = async () => {
    const current = gate.now();
    if (current < gate.cooldownUntil) {
      const remainingSec = Math.ceil((gate.cooldownUntil - current) / 1000);
      throw new ToolError(governmentLimitedMessage(remainingSec));
    }
    const waitMs = gate.lastRequestAt + gate.minIntervalMs - current;
    if (waitMs > 0) await gate.sleep(waitMs);
    const afterWait = gate.now();
    if (afterWait < gate.cooldownUntil) {
      const remainingSec = Math.ceil((gate.cooldownUntil - afterWait) / 1000);
      throw new ToolError(governmentLimitedMessage(remainingSec));
    }
    gate.lastRequestAt = afterWait;
  };
  const next = gate.queue.then(run, run);
  gate.queue = next.catch(() => {});
  await next;
}

async function readBoundedText(response: Response, maxBytes: number, tooLargeMessage: string): Promise<string> {
  const rawLength = response.headers.get("content-length");
  if (rawLength && /^\d+$/.test(rawLength.trim()) && Number(rawLength.trim()) > maxBytes) {
    await response.body?.cancel().catch(() => {});
    throw new ToolError(tooLargeMessage);
  }
  if (response.body) {
    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    const parts: string[] = [];
    let total = 0;
    try {
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        total += value.byteLength;
        if (total > maxBytes) {
          await reader.cancel().catch(() => {});
          throw new ToolError(tooLargeMessage);
        }
        parts.push(decoder.decode(value, {stream: true}));
      }
      parts.push(decoder.decode());
      return parts.join("");
    } finally {
      reader.releaseLock();
    }
  }
  const text = await response.text();
  if (new TextEncoder().encode(text).byteLength > maxBytes) {
    throw new ToolError(tooLargeMessage);
  }
  return text;
}

async function ecfrFetch(fetchFn: FetchFn, path: string, params?: Record<string, string | string[]>, timeoutMs = DEFAULT_TIMEOUT_MS): Promise<Response> {
  const gate = getLiveGate(fetchFn);
  await acquireLiveSlot(gate);
  const url = buildUrl(path, params);
  let response: Response;
  try {
    response = await fetchFn(url, {
      headers: {"User-Agent": USER_AGENT, Accept: "*/*"},
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (err) {
    const isTimeout = err instanceof Error && (err.name === "TimeoutError" || err.name === "AbortError");
    throw new ToolError(governmentUnavailableMessage(isTimeout ? "timed out" : "could not connect"));
  }
  if (response.status >= 400) {
    const text = await response.text().catch(() => "");
    if (response.status === 429) {
      const retryAfter = parseRetryAfterSeconds(response.headers.get("Retry-After"), gate.now());
      const cooldownSec = retryAfter !== null ? retryAfter : DEFAULT_COOLDOWN_SECONDS;
      gate.cooldownUntil = Math.max(gate.cooldownUntil, gate.now() + cooldownSec * 1000);
      throw new UpstreamError(governmentLimitedMessage(retryAfter), 429);
    }
    const msg = formatError(response.status, text, path, params);
    if (response.status === 404) throw new NotFoundError(msg);
    throw new UpstreamError(msg, response.status);
  }
  return response;
}

async function getJson(fetchFn: FetchFn, path: string, params?: Record<string, string | string[]>, timeoutMs = DEFAULT_TIMEOUT_MS): Promise<Obj> {
  const response = await ecfrFetch(fetchFn, path, params, timeoutMs);
  const text = await readBoundedText(
    response,
    MAX_LIVE_JSON_BYTES,
    "This eCFR API response exceeds the hosted 16 MB size limit. Narrow the request with a part, subpart, or section filter."
  );
  let parsed: unknown;
  try {
    parsed = parseJson(text);
  } catch {
    throw new ToolError(governmentUnavailableMessage("sent an unreadable response"));
  }
  if (parsed === null) return {};
  if (Array.isArray(parsed)) return {_list: parsed};
  if (typeof parsed !== "object") {
    throw new ToolError(governmentUnavailableMessage("sent an unreadable response"));
  }
  return parsed as Obj;
}

async function getXml(fetchFn: FetchFn, path: string, params?: Record<string, string | string[]>, timeoutMs = DEFAULT_TIMEOUT_MS,
  tooLargeMessage = "This eCFR XML response exceeds the hosted 4 MB size limit. Narrow the request to a specific section, subpart, or smaller part (or omit raw_xml for paginated text)."): Promise<string> {
  const response = await ecfrFetch(fetchFn, path, params, timeoutMs);
  const text = await readBoundedText(response, MAX_LIVE_XML_BYTES, tooLargeMessage);
  if (!text.trim() || HTML_PAGE_RE.test(text)) {
    throw new ToolError(governmentUnavailableMessage("sent an unreadable response"));
  }
  return text;
}

// ---------- Shared live helpers ----------

async function resolveDateLive(fetchFn: FetchFn, titleNumber: number): Promise<string> {
  const data = await getJson(fetchFn, "/api/versioner/v1/titles.json");
  const titles = asList(data.titles);
  for (const item of titles) {
    const t = safeDict(item);
    if (safeInt(t.number) === titleNumber) {
      const utd = t.up_to_date_as_of;
      if (typeof utd !== "string" || !strip(utd)) {
        const reason = truthy(t.reserved) ? "this title is marked 'reserved'" : "the API did not return up_to_date_as_of";
        throw new ToolError(`Cannot resolve a date for title ${titleNumber}: ${reason}. Reserved or un-issued titles have no published content.`);
      }
      return utd;
    }
  }
  throw new ToolError(`Title ${titleNumber} not found in eCFR titles list.`);
}

async function allVersions(
  fetchFn: FetchFn,
  titleNumber: number,
  params: Record<string, string>,
  budget?: {remaining: number},
): Promise<{versions: Obj[]; meta: Obj; complete: boolean}> {
  if (budget && budget.remaining <= 0) {
    return {versions: [], meta: {}, complete: false};
  }
  if (budget) budget.remaining--;
  const path = `/api/versioner/v1/versions/title-${titleNumber}`;
  const first = await getJson(fetchFn, path, params);
  const versions = asList(first.content_versions).map(safeDict);
  const meta = safeDict(first.meta);
  const pages = safeInt(meta.total_pages, 1) || 1;
  const maxPage = Math.min(pages, MAX_VERSION_PAGES);
  let fetched = 1;
  for (let page = 2; page <= maxPage; page++) {
    if (budget && budget.remaining <= 0) {
      return {versions, meta, complete: false};
    }
    if (budget) budget.remaining--;
    const more = await getJson(fetchFn, path, {...params, page: String(page)});
    for (const v of asList(more.content_versions)) versions.push(safeDict(v));
    fetched = page;
  }
  return {versions, meta, complete: pages <= MAX_VERSION_PAGES && fetched >= pages};
}

function compareRank(a: [string, boolean, string], b: [string, boolean, string]): number {
  if (a[0] !== b[0]) return a[0] < b[0] ? -1 : 1;
  if (a[1] !== b[1]) return a[1] ? 1 : -1;
  if (a[2] !== b[2]) return a[2] < b[2] ? -1 : 1;
  return 0;
}

function latestVersions(versions: Obj[]): Map<string, Obj> {
  const latest = new Map<string, Obj>();
  for (const v of versions) {
    const ident = v.identifier;
    if (!ident) continue;
    const kept = latest.get(ident);
    const rank: [string, boolean, string] = [String(v.date || ""), Boolean(v.removed), String(v.issue_date || "")];
    if (!kept) {
      latest.set(ident, v);
    } else {
      const keptRank: [string, boolean, string] = [String(kept.date || ""), Boolean(kept.removed), String(kept.issue_date || "")];
      if (compareRank(rank, keptRank) > 0) latest.set(ident, v);
    }
  }
  return latest;
}

const ROMAN_PAIRS: [number, string][] = [[10, "X"], [9, "IX"], [5, "V"], [4, "IV"], [1, "I"]];
function toRoman(num: number): string {
  let out = "";
  let n = num;
  for (const [val, letters] of ROMAN_PAIRS) {
    while (n >= val) {
      out += letters;
      n -= val;
    }
  }
  return out;
}

function walkStructure(node: unknown, targetType = "section"): Obj[] {
  if (!node || typeof node !== "object" || Array.isArray(node)) return [];
  const n = node as Obj;
  const collected: Obj[] = [];
  if (n.type === targetType) {
    collected.push({
      identifier: n.identifier ?? null,
      label: n.label ?? null,
      label_description: n.label_description ?? null,
      size: n.size ?? null,
      received_on: n.received_on ?? null,
    });
  }
  for (const child of asList(n.children)) {
    collected.push(...walkStructure(child, targetType));
  }
  return collected;
}

const SLUG_RE = /^[a-z0-9][a-z0-9-]*$/;

function validateAgencySlugs(value: unknown): string[] | null {
  if (value === null || value === undefined) return null;
  const items = typeof value === "string" ? [value] : Array.isArray(value) ? value : [value];
  const slugs: string[] = [];
  for (const item of items) {
    const s = stripOrNone(item);
    if (s === null) throw new ToolError("agency_slugs entries cannot be empty or whitespace.");
    const low = s.toLowerCase();
    if (low.length > 100 || !SLUG_RE.test(low)) {
      throw new ToolError(`agency_slugs entry ${repr(item)} is not a valid agency slug (lowercase letters, digits, hyphens). Use list_agencies() to find slugs.`);
    }
    slugs.push(low);
  }
  return slugs.length ? slugs : null;
}

async function checkAgencySlugs(fetchFn: FetchFn, slugs: string[]): Promise<void> {
  const data = await getJson(fetchFn, "/api/admin/v1/agencies.json");
  const known = new Map<string, string>();
  const aliases = new Map<string, string>();
  const walk = (agency: Obj) => {
    if (agency.slug) {
      known.set(agency.slug, agency.name || agency.slug);
      if (agency.short_name) aliases.set(String(agency.short_name).toLowerCase(), agency.slug);
    }
    for (const child of asList(agency.children)) walk(safeDict(child));
  };
  for (const agency of asList(data.agencies)) walk(safeDict(agency));
  if (!known.size) return;
  const knownKeys = [...known.keys()];
  for (const slug of slugs) {
    if (known.has(slug)) continue;
    const guesses: string[] = [];
    const alias = aliases.get(slug);
    if (alias) guesses.push(alias);
    const words = slug.split("-").filter(w => w.length > 2);
    if (words.length) {
      for (const k of knownKeys) {
        if (words.every(w => k.includes(w))) guesses.push(k);
      }
    }
    guesses.push(...closeMatches(slug, knownKeys, 3, 0.6));
    const unique = [...new Set(guesses)].slice(0, 5);
    const hint = unique.length ? ` Did you mean: ${unique.join(", ")}?` : "";
    throw new ToolError(`agency_slugs entry ${repr(slug)} is not an eCFR agency, so the search would silently find nothing.${hint} list_agencies() lists every slug.`);
  }
}

const EXCERPT_TAGS = /<[^>]+>/g;

/** eCFR's search highlights (<strong>) dropped, entities decoded, whitespace collapsed. */
function plainText(text: string): string {
  return unescapeHtml(text.replace(EXCERPT_TAGS, "")).trim().replace(/\s+/g, " ");
}

/** A search hit's headings with eCFR's highlight tags removed (text values only). */
function plainHeadings(headings: unknown): unknown {
  if (!headings || typeof headings !== "object" || Array.isArray(headings)) return headings;
  return Object.fromEntries(Object.entries(headings).map(([k, v]) => [k, typeof v === "string" ? plainText(v) : v]));
}

function plainExcerpts(data: Obj): Obj {
  const out = {...data};
  const rows: Obj[] = [];
  for (const rawRow of asList(data.results)) {
    const row = {...safeDict(rawRow)};
    if (typeof row.full_text_excerpt === "string") {
      row.full_text_excerpt = plainText(row.full_text_excerpt);
    }
    if (row.headings !== undefined) row.headings = plainHeadings(row.headings);
    for (const key of ["hierarchy", "hierarchy_headings", "headings"]) {
      if (row[key] && typeof row[key] === "object" && !Array.isArray(row[key])) {
        row[key] = Object.fromEntries(Object.entries(row[key]).filter(([, v]) => v !== null && v !== undefined));
      }
    }
    rows.push(row);
  }
  out.results = rows;
  return out;
}

async function onlyCurrent(fetchFn: FetchFn, data: Obj): Promise<Obj> {
  const rows = asList(data.results).map(safeDict);
  const parts: [string, string][] = [];
  const seenParts = new Set<string>();
  for (const row of rows) {
    const h = safeDict(row.hierarchy);
    const t = String(h.title || "");
    const p = String(h.part || "");
    const k = `${t}|${p}`;
    if (t && p && !seenParts.has(k)) {
      seenParts.add(k);
      parts.push([t, p]);
    }
  }
  const latest = new Map<string, Map<string, Obj>>();
  const incompleteParts = new Set<string>();
  const budget = {remaining: MAX_ONLY_CURRENT_SUBREQUESTS};
  const checkedParts = parts.slice(0, CURRENT_CHECK_PARTS);
  for (let i = 0; i < checkedParts.length; i++) {
    const [titleS, partS] = checkedParts[i];
    const partKey = `${titleS}|${partS}`;
    const titleN = safeInt(titleS);
    if (titleN === null) continue;
    if (budget.remaining <= 0) {
      incompleteParts.add(partKey);
      continue;
    }
    try {
      const {versions, complete} = await allVersions(fetchFn, titleN, {part: partS}, budget);
      if (!complete) incompleteParts.add(partKey);
      else latest.set(partKey, latestVersions(versions));
    } catch (err) {
      incompleteParts.add(partKey);
      if (err instanceof ToolError && err.message.includes("limiting requests")) {
        for (let j = i + 1; j < checkedParts.length; j++) {
          incompleteParts.add(`${checkedParts[j][0]}|${checkedParts[j][1]}`);
        }
        break;
      }
    }
  }

  const kept: Obj[] = [];
  const seen = new Set<string>();
  let duplicates = 0;
  const superseded = new Map<string, Obj>();
  const supersededHits = new Map<string, number>();
  const removed = new Map<string, Obj>();
  let unchecked = 0;
  const currentIds = new Set<string>();

  for (const row of rows) {
    const h = safeDict(row.hierarchy);
    const titleS = String(h.title || "");
    const partS = String(h.part || "");
    const ident: string | undefined = h.section || h.appendix;
    const partKey = `${titleS}|${partS}`;
    const history = incompleteParts.has(partKey) ? undefined : latest.get(partKey);
    const newest = history && ident ? history.get(ident) : undefined;
    if (!newest || !ident) {
      row.current_check = "not checked";
      unchecked++;
      kept.push(row);
      continue;
    }
    const rowKey = `${titleS}|${ident}`;
    const starts = String(row.starts_on || "");
    if (newest.removed) {
      if (!removed.has(rowKey)) {
        removed.set(rowKey, {section: ident, removed_on: newest.date ?? null, matched_text_from: starts});
      }
      continue;
    }
    if (!starts) {
      row.current_check = "not checked";
      unchecked++;
      kept.push(row);
      continue;
    }
    if (starts < String(newest.date || "")) {
      if (!superseded.has(rowKey)) {
        superseded.set(rowKey, {section: ident, matched_text_from: starts, current_version_from: newest.date ?? null});
      }
      supersededHits.set(rowKey, (supersededHits.get(rowKey) ?? 0) + 1);
      continue;
    }
    if (seen.has(rowKey)) {
      duplicates++;
      continue;
    }
    seen.add(rowKey);
    currentIds.add(rowKey);
    kept.push(row);
  }
  // Older copies of a section whose current version is also in the results were only duplicates.
  const replaced = [...superseded.entries()].filter(([k]) => !currentIds.has(k)).map(([, v]) => v);
  for (const [k, n] of supersededHits) if (currentIds.has(k)) duplicates += n;

  const result: Obj = {...data, results: kept};
  const meta = safeDict(data.meta);
  if (meta.total_count !== undefined && meta.total_count !== null) {
    result.meta = {...meta, total_count_note: "total_count and total_pages are eCFR's counts of matching hits before this server dropped "
      + "older copies and replaced or removed sections, so fewer results can come back; current_check says what was dropped on this page."};
  }
  const check: Obj = {
    hits_on_page: rows.length,
    kept: kept.length,
    older_copies_dropped: duplicates,
  };
  if (replaced.length) check.superseded = replaced;
  if (removed.size) check.removed = [...removed.values()];
  if (unchecked) check.not_checked = unchecked;
  const notes: string[] = [];
  if (replaced.length) {
    notes.push(`${replaced.length} section(s) matched only in text that has since been replaced; the current version (current_version_from) does not match this search. Read it with get_cfr_content before relying on the old wording.`);
  }
  if (removed.size) {
    notes.push(`${removed.size} section(s) in the hits have been removed (removed_on).`);
  }
  if (unchecked) {
    notes.push(`${unchecked} hit(s) could not be checked against the version history (marked current_check='not checked'); narrow the search to check them.`);
  }
  if (notes.length) check.note = notes.join(" ");
  result.current_check = check;
  return result;
}

// ---------- Paragraph diff for compare_versions ----------

type Opcode = [op: "equal" | "replace" | "delete" | "insert", i1: number, i2: number, j1: number, j2: number];

/** LCS-based sequence diff producing difflib-compatible opcodes. */
function diffOpcodes(a: string[], b: string[]): {ops: Opcode[]; coarse: boolean} {
  const m = a.length;
  const n = b.length;
  // Trim common prefix and suffix first for speed.
  let prefix = 0;
  while (prefix < m && prefix < n && a[prefix] === b[prefix]) prefix++;
  let suffix = 0;
  while (suffix < m - prefix && suffix < n - prefix && a[m - 1 - suffix] === b[n - 1 - suffix]) suffix++;

  const ops: Opcode[] = [];
  let coarse = false;
  if (prefix > 0) ops.push(["equal", 0, prefix, 0, prefix]);

  const am = m - prefix - suffix;
  const bn = n - prefix - suffix;
  if (am === 0 && bn > 0) {
    ops.push(["insert", prefix, prefix, prefix, prefix + bn]);
  } else if (bn === 0 && am > 0) {
    ops.push(["delete", prefix, prefix + am, prefix, prefix]);
  } else if (am > 0 && bn > 0) {
    // Standard DP LCS on the middle slice (sections are typically < 500 paragraphs).
    if (am * bn <= 2_000_000) {
      const cols = bn + 1;
      const dp = new Uint32Array((am + 1) * cols);
      for (let i = am - 1; i >= 0; i--) {
        const ai = a[prefix + i];
        for (let j = bn - 1; j >= 0; j--) {
          if (ai === b[prefix + j]) dp[i * cols + j] = dp[(i + 1) * cols + (j + 1)] + 1;
          else dp[i * cols + j] = Math.max(dp[(i + 1) * cols + j], dp[i * cols + (j + 1)]);
        }
      }
      const matches: [number, number][] = [];
      let i = 0;
      let j = 0;
      while (i < am && j < bn) {
        if (a[prefix + i] === b[prefix + j]) {
          matches.push([prefix + i, prefix + j]);
          i++;
          j++;
        } else if (dp[(i + 1) * cols + j] >= dp[i * cols + (j + 1)]) {
          i++;
        } else {
          j++;
        }
      }
      matches.push([prefix + am, prefix + bn]);
      let ci = prefix;
      let cj = prefix;
      for (const [mi, mj] of matches) {
        if (ci < mi && cj < mj) ops.push(["replace", ci, mi, cj, mj]);
        else if (ci < mi) ops.push(["delete", ci, mi, cj, mj]);
        else if (cj < mj) ops.push(["insert", ci, mi, cj, mj]);
        if (mi < prefix + am) {
          // Merge contiguous equals
          const last = ops[ops.length - 1];
          if (last && last[0] === "equal" && last[2] === mi && last[4] === mj) {
            last[2] = mi + 1;
            last[4] = mj + 1;
          } else {
            ops.push(["equal", mi, mi + 1, mj, mj + 1]);
          }
        }
        ci = mi + 1;
        cj = mj + 1;
      }
    } else {
      coarse = true;
      ops.push(["replace", prefix, prefix + am, prefix, prefix + bn]);
    }
  }

  if (suffix > 0) ops.push(["equal", m - suffix, m, n - suffix, n]);
  return {ops, coarse};
}

function textChanges(before: Obj, after: Obj): {changes: Obj[]; coarse: boolean} {
  const changes: Obj[] = [];
  if ((before.heading ?? null) !== (after.heading ?? null)) {
    changes.push({change: "heading", before: before.heading ?? null, after: after.heading ?? null});
  }
  const oldP: string[] = before.paragraphs ?? [];
  const newP: string[] = after.paragraphs ?? [];
  const names: Record<string, string> = {replace: "changed", delete: "removed", insert: "added"};
  const {ops, coarse} = diffOpcodes(oldP, newP);
  for (const [op, i1, i2, j1, j2] of ops) {
    if (op === "equal") continue;
    const change: Obj = {change: names[op], before_paragraph: i1 + 1, after_paragraph: j1 + 1};
    if (i2 > i1) change.before = oldP.slice(i1, i2);
    if (j2 > j1) change.after = newP.slice(j1, j2);
    changes.push(change);
  }
  for (const key of ["tables", "notes", "examples"]) {
    const oldItems = asList(before[key]);
    const newItems = asList(after[key]);
    if (JSON.stringify(oldItems) !== JSON.stringify(newItems)) {
      changes.push({
        change: key,
        before_count: oldItems.length,
        after_count: newItems.length,
        detail: `${key} differ (${oldItems.length} before, ${newItems.length} after); compare 'before' and 'after'`,
      });
    }
  }
  for (const key of ["citations", "editorial_notes", "images"]) {
    const oldItems = asList(before[key]);
    const newItems = asList(after[key]);
    if (JSON.stringify(oldItems) !== JSON.stringify(newItems)) {
      changes.push({change: key, before: oldItems, after: newItems});
    }
  }
  for (const key of ["authority", "source"]) {
    if ((before[key] ?? null) !== (after[key] ?? null)) {
      changes.push({change: key, before: before[key] ?? null, after: after[key] ?? null});
    }
  }
  if (JSON.stringify(before.pending_amendments ?? []) !== JSON.stringify(after.pending_amendments ?? [])) {
    changes.push({
      change: "pending amendment link",
      before: before.pending_amendments ?? [],
      after: after.pending_amendments ?? [],
    });
  }
  return {changes, coarse};
}

// ---------- The 5 LIVE_TOOLS ----------

async function searchCfr(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("search_cfr", raw);
  const q0 = stripOrNone(a.query);
  if (q0 === null) throw new ToolError("query is required and cannot be empty or whitespace-only.");
  const q = clampStrLen(q0, "query", 500);
  if (q.includes("\x00")) throw new ToolError("query contains null byte.");

  const perPage = clamp(a.per_page, "per_page", 1, SEARCH_MAX_PER_PAGE);
  const page = clamp(a.page, "page", 1, SEARCH_MAX_TOTAL);
  if (page * perPage > SEARCH_MAX_TOTAL) {
    throw new ToolError(`page ${page} of ${perPage} reaches past result ${group(String(SEARCH_MAX_TOTAL))}, eCFR's limit. Narrow the search with title, chapter or part filters instead.`);
  }
  let title: number | null = a.title !== null ? validateTitle(a.title, "title") : null;
  for (const [field, rawVal] of [["section", a.section], ["part", a.part], ["subpart", a.subpart]] as const) {
    const cited = citedTitle(rawVal);
    if (cited !== null && title === null) title = validateTitle(Number(cited), "title");
    checkCitedTitle(rawVal, title !== null ? title : 48, field, "title");
  }
  let assumedTitle = false;
  if (title === null && (a.chapter !== null || a.part !== null || a.subpart !== null || a.section !== null)) {
    title = 48;
    assumedTitle = true;
  }
  const chapter = validateChapter(a.chapter, title);
  const part = coerceCfrStr(a.part, "part", {stripPrefixes: true});
  const subpart = coerceCfrStr(a.subpart, "subpart", {stripPrefixes: true});
  const section = coerceCfrStr(a.section, "section", {stripPrefixes: true, stripCites: true});
  if (title === 48 && chapter) {
    if (part) checkTitle48Chapter(chapter, part);
    if (subpart) checkTitle48Chapter(chapter, subpart);
    if (section) checkTitle48Chapter(chapter, section);
  }
  const lastModifiedAfter = validateDate(a.last_modified_after, "last_modified_after");
  const lastModifiedBefore = validateDate(a.last_modified_before, "last_modified_before");
  if (lastModifiedAfter && lastModifiedBefore && lastModifiedAfter > lastModifiedBefore) {
    throw new ToolError(`last_modified_after (${lastModifiedAfter}) is after last_modified_before (${lastModifiedBefore}).`);
  }
  let orderClean = stripOrNone(a.order);
  if (orderClean !== null) {
    orderClean = orderClean.toLowerCase();
    if (!SEARCH_ORDERS.has(orderClean)) {
      const sorted = [...SEARCH_ORDERS].sort().map(s => `'${s}'`).join(", ");
      throw new ToolError(`order must be one of [${sorted}]. Got ${repr(a.order)}.`);
    }
  }
  const slugs = validateAgencySlugs(a.agency_slugs);
  if (slugs) await checkAgencySlugs(fetchFn, slugs);

  const params: Record<string, string | string[]> = {query: q};
  if (title !== null) params["hierarchy[title]"] = String(title);
  if (chapter) params["hierarchy[chapter]"] = chapter;
  if (part) params["hierarchy[part]"] = part;
  if (subpart) params["hierarchy[subpart]"] = subpart;
  if (section) params["hierarchy[section]"] = section;
  if (a.current_only) params.date = "current";
  if (lastModifiedAfter) params.last_modified_on_or_after = lastModifiedAfter;
  if (lastModifiedBefore) params.last_modified_on_or_before = lastModifiedBefore;
  if (orderClean) params.order = orderClean;
  if (slugs) params["agency_slugs[]"] = slugs;
  params.per_page = String(perPage);
  params.page = String(page);

  const data = plainExcerpts(await getJson(fetchFn, "/api/search/v1/results", params));
  if (!asList(data.results).length && title !== null && title !== 48 && chapter && /^\d+$/.test(chapter)) {
    const chNum = Number(chapter);
    if (chNum > 0 && chNum < 40) {
      const roman = toRoman(chNum);
      let probe: Obj | null = null;
      try {
        probe = await getJson(fetchFn, "/api/search/v1/results", {...params, "hierarchy[chapter]": roman, per_page: "1", page: "1"});
      } catch (err) {
        if (!(err instanceof ToolError)) throw err;
        probe = null;
      }
      if (probe && asList(probe.results).length) {
        throw new ToolError(`Title ${title} numbers its chapters in Roman numerals, so chapter='${chapter}' finds nothing. Use chapter='${roman}'.`);
      }
    }
  }
  if (assumedTitle) data.title_assumed = "48 (no title was given; pass title= to search another title)";
  if (!a.current_only) return data as Py;
  return await onlyCurrent(fetchFn, data) as Py;
}

async function getVersionHistory(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("get_version_history", raw);
  const title = validateTitle(a.title_number);
  checkCitedTitle(a.section, title, "section");
  checkCitedTitle(a.part, title, "part");
  checkCitedTitle(a.subpart, title, "subpart");
  const part = coerceCfrStr(a.part, "part", {stripPrefixes: true});
  const section = coerceCfrStr(a.section, "section", {stripPrefixes: true, stripCites: true});
  const subpart = coerceCfrStr(a.subpart, "subpart", {stripPrefixes: true});
  const sinceDate = validateDate(a.since_date, "since_date");
  const untilDate = validateDate(a.until_date, "until_date");
  if (sinceDate && untilDate && sinceDate > untilDate) {
    throw new ToolError(`since_date (${sinceDate}) is after until_date (${untilDate}).`);
  }
  const perPage = clamp(a.per_page, "per_page", 1, VERSION_PAGE);
  const page = clamp(a.page, "page", 1, 10_000);

  if (!(part || section || subpart)) {
    throw new ToolError("get_version_history requires at least one of: part, subpart, section.");
  }
  const params: Record<string, string> = {};
  if (part) params.part = part;
  if (section) params.section = section;
  if (subpart) params.subpart = subpart;

  const {versions: rawVersions, meta, complete} = await allVersions(fetchFn, title, params);
  if (!rawVersions.length) {
    const what = section ? `section ${section}` : subpart ? `subpart ${subpart}` : `part ${part}`;
    throw new ToolError(`eCFR has no version history for ${what} in title ${title}, so it is not listed for this filter; it may not be in this title. Check the identifier and title_number: for example 200.318 is 2 CFR, not 48 CFR.`);
  }
  const totalListed = rawVersions.length;
  let versions = rawVersions;
  if (sinceDate) versions = versions.filter(v => String(v.date || "") >= sinceDate);
  if (untilDate) versions = versions.filter(v => String(v.date || "") <= untilDate);
  versions.sort((x, y) => {
    const a1 = String(x.identifier || "");
    const b1 = String(y.identifier || "");
    if (a1 !== b1) return a1 < b1 ? -1 : 1;
    const a2 = String(x.date || "");
    const b2 = String(y.date || "");
    if (a2 !== b2) return a2 < b2 ? -1 : 1;
    const a3 = String(x.issue_date || "");
    const b3 = String(y.issue_date || "");
    return a3 < b3 ? -1 : a3 > b3 ? 1 : 0;
  });
  const total = versions.length;
  const totalPages = Math.max(1, Math.ceil(total / perPage));
  if (page > totalPages) {
    throw new ToolError(`page=${page} does not exist; there are ${totalPages} page(s) of ${perPage}.`);
  }
  const shown = versions.slice((page - 1) * perPage, page * perPage).map(v => {
    const copy = Object.fromEntries(Object.entries(v).filter(([k]) => k !== "title"));
    copy.name = cleanHeading(copy.name);
    return copy;
  });
  const result: Obj = {
    title,
    content_versions: shown,
    total_count: total,
    page,
    per_page: perPage,
    total_pages: totalPages,
    latest_amendment_date: meta.latest_amendment_date ?? null,
    latest_issue_date: meta.latest_issue_date ?? null,
  };
  for (const [k, v] of [["part", part], ["subpart", subpart], ["section", section], ["since_date", sinceDate], ["until_date", untilDate]] as const) {
    if (v) result[k] = v;
  }
  if (total !== totalListed) result.total_before_date_filter = totalListed;
  if (!complete) {
    const cap = group(String(MAX_VERSION_PAGES * VERSION_PAGE));
    result.truncated = true;
    result.note = `eCFR lists more than ${cap} versions here; only the first ${cap} were read. Ask for a subpart or section.`;
  } else if (page < totalPages) {
    result.note = `Showing page ${page} of ${totalPages}; call again with page=${page + 1} for more.`;
  } else if (total === 0) {
    result.note = "No versions are dated in that range.";
  }
  return result as Py;
}

async function findRecentChanges(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("find_recent_changes", raw);
  const sinceDate = validateDate(a.since_date, "since_date");
  if (sinceDate === null) throw new ToolError("since_date is required (YYYY-MM-DD).");
  const title = validateTitle(a.title, "title");
  checkCitedTitle(a.part, title, "part", "title");
  const chapter = validateChapter(a.chapter, title);
  const part = coerceCfrStr(a.part, "part", {stripPrefixes: true});
  if (title === 48 && chapter && part) checkTitle48Chapter(chapter, part);
  const perPage = clamp(a.per_page, "per_page", 1, SEARCH_MAX_PER_PAGE);
  const page = clamp(a.page, "page", 1, 10_000);

  const params: Record<string, string> = {"issue_date[gte]": sinceDate};
  if (part) params.part = part;
  let {versions, complete} = await allVersions(fetchFn, title, params);

  if (chapter) {
    if (title === 48) {
      versions = versions.filter(v => v.part !== null && v.part !== undefined && title48Chapter(String(v.part)) === chapter);
    } else {
      const date = await resolveDateLive(fetchFn, title);
      const tree = await getJson(fetchFn, `/api/versioner/v1/structure/${date}/title-${title}.json`, {chapter});
      const owned = new Set(walkStructure(tree, "part").map(n => String(n.identifier)));
      versions = versions.filter(v => owned.has(String(v.part)));
    }
  }

  const changes: Obj[] = versions.map(v => {
    const change = v.removed ? "removed" : v.substantive ? "amended" : "re-issued, no text change";
    return {
      identifier: v.identifier ?? null,
      name: cleanHeading(v.name ?? null),
      type: v.type ?? null,
      part: v.part ?? null,
      subpart: v.subpart ?? null,
      change,
      amendment_date: v.amendment_date || v.date || null,
      issue_date: v.issue_date ?? null,
      substantive: v.substantive ?? null,
      removed: Boolean(v.removed),
    };
  });
  changes.sort((x, y) => {
    const xi = String(x.issue_date || "");
    const yi = String(y.issue_date || "");
    if (xi !== yi) return xi > yi ? -1 : 1;
    const xa = String(x.amendment_date || "");
    const ya = String(y.amendment_date || "");
    return xa > ya ? -1 : xa < ya ? 1 : 0;
  });

  const total = changes.length;
  const totalPages = Math.max(1, Math.ceil(total / perPage));
  if (page > totalPages) {
    throw new ToolError(`page=${page} does not exist; there are ${totalPages} page(s) of ${perPage}.`);
  }
  const shown = changes.slice((page - 1) * perPage, page * perPage);
  const summary: Record<string, number> = {
    amended: changes.filter(c => c.change === "amended").length,
    removed: changes.filter(c => c.change === "removed").length,
    "re-issued, no text change": changes.filter(c => c.change === "re-issued, no text change").length,
  };
  const result: Obj = {
    title,
    since_date: sinceDate,
    total_count: total,
    summary,
    page,
    per_page: perPage,
    total_pages: totalPages,
    changes: shown,
  };
  if (chapter) result.chapter = chapter;
  if (part) result.part = part;
  if (!complete) {
    const cap = group(String(MAX_VERSION_PAGES * VERSION_PAGE));
    result.truncated = true;
    result.note = `eCFR lists more than ${cap} versions for this filter; only the first ${cap} were read. Use a later since_date or a part filter.`;
  } else if (page < totalPages) {
    result.note = `Showing page ${page} of ${totalPages}; call again with page=${page + 1} for more.`;
  }
  return result as Py;
}

async function getCorrections(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("get_corrections", raw);
  const title = validateTitle(a.title_number);
  const limit = clamp(a.limit, "limit", 1, 1000);
  const sinceYear = a.since_year !== null ? clamp(a.since_year, "since_year", 1995, 2100) : null;
  checkCitedTitle(a.section, title, "section");
  checkCitedTitle(a.part, title, "part");
  const section = coerceCfrStr(a.section, "section", {stripPrefixes: true, stripCites: true});
  const part = coerceCfrStr(a.part, "part", {stripPrefixes: true});
  const chapter = validateChapter(a.chapter, title);
  if (title === 48 && chapter) {
    if (section) checkTitle48Chapter(chapter, section);
    if (part) checkTitle48Chapter(chapter, part);
  }

  const data = await getJson(fetchFn, "/api/admin/v1/corrections.json", {title: String(title)});
  let corrections = asList(data.ecfr_corrections).map(safeDict);
  const total = corrections.length;

  if (sinceYear !== null) {
    corrections = corrections.filter(c => (safeInt(c.year, 0) ?? 0) >= sinceYear);
  }
  if (section || part || chapter) {
    corrections = corrections.filter(c =>
      asList(c.cfr_references).some(ref => {
        const h = safeDict(safeDict(ref).hierarchy);
        return (!section || String(h.section) === section)
          && (!part || String(h.part) === part)
          && (!chapter || String(h.chapter) === chapter);
      }),
    );
  }
  corrections.sort((x, y) => {
    const xc = String(x.error_corrected || "");
    const yc = String(y.error_corrected || "");
    if (xc !== yc) return xc > yc ? -1 : 1;
    return (Number(y.position || 0)) - (Number(x.position || 0));
  });

  const filteredCount = corrections.length;
  const truncated = filteredCount > limit;
  corrections = corrections.slice(0, limit);

  const result: Obj = {
    title,
    order: "newest first (by error_corrected)",
    corrections,
    count_returned: corrections.length,
    count_filtered: filteredCount,
    count_total: total,
    truncated,
    since_year: sinceYear,
    limit,
  };
  if (section) result.section = section;
  if (part) result.part = part;
  if (chapter) result.chapter = chapter;
  if (truncated) result.note = `Showing the newest ${limit} of ${filteredCount}; raise limit for older ones.`;
  return result as Py;
}

async function compareVersions(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("compare_versions", raw);
  const title = validateTitle(a.title_number);
  checkCitedTitle(a.section_id, title, "section_id");
  const sectionId = coerceCfrStr(a.section_id, "section_id", {stripPrefixes: true, stripCites: true});
  if (!sectionId) throw new ToolError("section_id is required. Pass a section like '15.305', not a whole part.");
  const dateBefore = validateDate(a.date_before, "date_before");
  let dateAfter = validateDate(a.date_after, "date_after");
  if (dateBefore === null || dateAfter === null) {
    throw new ToolError("Both date_before and date_after are required YYYY-MM-DD dates.");
  }
  if (dateBefore === dateAfter) {
    throw new ToolError(`date_before and date_after are identical (${dateBefore}); there is nothing to compare. Pick two distinct dates.`);
  }
  if (dateBefore > dateAfter) {
    throw new ToolError(`date_before (${dateBefore}) must be earlier than date_after (${dateAfter}).`);
  }
  let chapter = validateChapter(a.chapter, title);
  if (title === 48) chapter = checkTitle48Chapter(chapter, sectionId);

  const latest = await resolveDateLive(fetchFn, title);
  let later = "";
  if (dateAfter > latest) {
    if (dateBefore >= latest) {
      throw new ToolError(`date_before (${dateBefore}) must be earlier than eCFR's newest text for title ${title}, dated ${latest} (eCFR runs a few days behind); there is nothing to compare yet.`);
    }
    later = `eCFR's latest text for title ${title} is dated ${latest} (eCFR runs a few days behind), so this compares with the text as of ${latest}, not ${dateAfter}.`;
    dateAfter = latest;
  }
  const noted = (answer: Obj): Py => {
    if (later) answer.note = answer.note ? `${answer.note} ${later}` : later;
    return answer as Py;
  };

  const baseParams: Record<string, string> = {};
  if (chapter) baseParams.chapter = chapter;

  const textOn = async (day: string): Promise<Obj> => {
    try {
      const xml = await getXml(fetchFn, `/api/versioner/v1/full/${day}/title-${title}.xml`, {...baseParams, section: sectionId});
      return {date: day, ...parseXmlToText(xml, day)};
    } catch (err) {
      if (!(err instanceof NotFoundError)) throw err;
      if (day < ECFR_EARLIEST_DATE) {
        throw new ToolError(`eCFR has no available text snapshot for section ${sectionId} in title ${title} on ${day}. Older availability varies by title and section; use get_version_history to choose a recorded date. An unavailable old snapshot does not mean the section was added or removed.`);
      }
      return {date: day, present: false};
    }
  };

  const before = await textOn(dateBefore);
  const after = await textOn(dateAfter);
  if (before.present === false && after.present === false) {
    throw new ToolError(`Section ${sectionId} is not in the eCFR text of title ${title} on ${dateBefore} or on ${dateAfter}. Check the section number and title; get_version_history(section='${sectionId}', title_number=${title}) lists the dates it existed.`);
  }
  if (before.present === false || after.present === false) {
    const added = before.present === false;
    const missing = added ? dateBefore : dateAfter;
    const there = added ? after : before;
    const result: Obj = {
      section: sectionId,
      title,
      identical: false,
      change_count: 1,
      changes: [{
        change: added ? "section added" : "section removed",
        detail: `${sectionId} is not in the eCFR text on ${missing}; it is on ${there.date}.`,
      }],
      before,
      after,
      note: `${sectionId} was ${added ? "added" : "removed"} between ${dateBefore} and ${dateAfter}. get_version_history(section='${sectionId}', title_number=${title}) gives the exact date.`,
    };
    if (a.changes_only || sizeOf(result) > PAGE_CHARS) {
      result.before = {date: dateBefore, present: !added};
      result.after = {date: dateAfter, present: added};
      result.texts_omitted = true;
    }
    return noted(result);
  }

  const {changes, coarse} = textChanges(before, after);
  const result: Obj = {
    section: sectionId,
    title,
    identical: !changes.length,
    change_count: changes.length,
    changes,
    before,
    after,
  };
  if (coarse) {
    result.note = "Paragraph-level diffing was skipped because the section is too large; the differing block is shown as a single change.";
  }
  if (!changes.length) {
    result.note = `The parsed text is the same on ${dateBefore} and ${dateAfter}. A version history entry between these dates may be a re-issue or a link notice only.`;
  }
  if (!a.changes_only && sizeOf(result) <= PAGE_CHARS) return noted(result);

  const dropKeys = ["paragraphs", "tables", "notes", "examples", "citations", "editorial_notes", "images", "table_note", "hierarchy_metadata", "sections"];
  for (const side of [before, after]) {
    for (const k of dropKeys) delete side[k];
  }
  for (const c of changes) {
    if (c.change === "tables" || c.change === "notes" || c.change === "examples") {
      c.detail = `${c.change} differ (${c.before_count} before, ${c.after_count} after); full texts omitted — read each date with get_cfr_content to inspect them`;
    }
  }
  result.texts_omitted = true;
  const omittedNote = (a.changes_only ? "Only the changes are shown (changes_only)." : "Both full texts together are too long to send, so only the changes are shown.")
    + ` Read either full text with get_cfr_content(section='${sectionId}', title_number=${title}, `
    + (chapter ? `chapter=${repr(chapter)}, ` : "")
    + "date=...), which comes in pages.";
  result.note = coarse ? `${result.note} ${omittedNote}` : omittedNote;
  if (!changes.length) {
    result.note = `The parsed text is the same on ${dateBefore} and ${dateAfter}. ${result.note}`;
  }
  let budget = PAGE_CHARS - sizeOf({...result, changes: []});
  const kept: Obj[] = [];
  for (const change of changes) {
    budget -= sizeOf(change) + 1;
    if (budget < 0) break;
    kept.push(change);
  }
  if (kept.length < changes.length) {
    result.changes = kept;
    result.changes_truncated = true;
    result.note += ` Only the first ${kept.length} of ${changes.length} changes fit; compare two dates closer together (get_version_history lists the amendment dates).`;
  }
  return noted(result);
}

// ---------- Live fallbacks for the 8 copy tools ----------

async function getLatestDateLive(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("get_latest_date", raw);
  const title = validateTitle(a.title_number);
  const data = await getJson(fetchFn, "/api/versioner/v1/titles.json");
  for (const item of asList(data.titles)) {
    const t = safeDict(item);
    if (safeInt(t.number) === title) {
      const utd = t.up_to_date_as_of;
      if (typeof utd !== "string" || !strip(utd)) {
        throw new ToolError(`Title ${title} has no available content (reserved=${str(t.reserved ?? null)}). Reserved titles are placeholders in the CFR numbering scheme without published regulations.`);
      }
      return {
        title,
        name: t.name ?? null,
        up_to_date_as_of: utd,
        latest_amended_on: t.latest_amended_on ?? null,
        latest_issue_date: t.latest_issue_date ?? null,
        reserved: truthy(t.reserved ?? false),
      };
    }
  }
  throw new ToolError(`Title ${title} not found.`);
}

function alternateNoteLive(section: string, alternate: string, date: string, parsed: Obj | null): string {
  const head = `eCFR has no separate section for ${section} ${alternate}, so this is the basic clause ${section}`;
  const where = `a paragraph headed ${alternate} and its date, then the changes it makes.`;
  if (parsed === null) return `${head}. If it has an ${alternate}, it is printed inside its text: ${where}`;
  const paragraphs: string[] = [...(parsed.paragraphs ?? []), ...(parsed.sections ?? []).flatMap((u: Obj) => u.paragraphs ?? [])];
  const heading = new RegExp(`^\\*?${alternate}(?![A-Za-z0-9])`);
  if (paragraphs.some(p => heading.test(p))) return `${head}, with ${alternate} printed inside it: ${where}`;
  return `${head}. Its text on ${date} has no paragraph headed ${alternate}.`;
}

const laterDateNote = (asked: string, latest: string, title: number) =>
  `eCFR's latest text for title ${title} is dated ${latest} (eCFR runs a few days behind), so this is the text as of ${latest}, not ${asked}.`;

function addNote(answer: Obj, ...notes: string[]): Obj {
  const text = [answer.note, ...notes].filter(Boolean).join(" ");
  if (text) answer.note = text;
  return answer;
}

/** _id_key: a section, subpart or part number as numbers for ordering ('752.226-2' -> [752, 226, 2]). */
function idKey(identifier: string): number[] | null {
  const pieces = identifier.split(/[.-]/);
  if (!pieces.every(p => /^[0-9]+$/.test(p))) return null;
  return pieces.map(Number);
}

function compareKeys(a: number[], b: number[]): number {
  for (let i = 0; i < Math.min(a.length, b.length); i++) if (a[i] !== b[i]) return a[i] < b[i] ? -1 : 1;
  return a.length - b.length;
}

/** _reserved_covers: a reserved node's identifier ('752.7016-752.7024', '20-21', '14.202-2') takes in identifier. */
function reservedCovers(nodeId: string, identifier: string): boolean {
  nodeId = nodeId.trim();
  if (nodeId === identifier) return true;
  const want = idKey(identifier);
  if (want === null) return false;
  // A range is two numbers joined by a dash ('752.226-1 - 752.226-3'); numbers have dashes too, so try each.
  for (const m of nodeId.matchAll(/\s*-\s*/g)) {
    const low = idKey(nodeId.slice(0, m.index)), high = idKey(nodeId.slice(m.index! + m[0].length));
    if (!low || !high || compareKeys(low, want) > 0 || compareKeys(want, high) > 0) continue;
    // Parts ('20-21') are plain numbers; sections and subparts stay inside one part.
    if ((low.length === 1 && high.length === 1 && want.length === 1) || (low[0] === high[0] && high[0] === want[0])) return true;
  }
  return false;
}

/** _reserved_node: the reserved node of this kind in a structure tree that covers identifier. */
function reservedNode(node: unknown, kind: string, identifier: string): Obj | null {
  const n = safeDict(node);
  if (truthy(n.reserved ?? false) && n.type === kind && typeof n.identifier === "string" && reservedCovers(n.identifier, identifier)) return n;
  for (const child of asList(n.children)) {
    const found = reservedNode(child, kind, identifier);
    if (found) return found;
  }
  return null;
}

function dayBefore(ymd: string): string {
  const d = new Date(`${ymd}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() - 1);
  return d.toISOString().slice(0, 10);
}

/** _why_missing: why eCFR has no text for a section, subpart or part (removed, or reserved); null if it can't tell.
 * Only asked after eCFR answered "not found", so answers for text that exists never change. */
async function whyMissing(fetchFn: FetchFn, title: number, date: string, section: string | null, subpart: string | null, part: string | null): Promise<string | null> {
  const [kind, identifier] = section ? ["section", section] : subpart ? ["subpart", subpart] : part ? ["part", part] : [null, null];
  if (!kind || !identifier) return null;
  const Kind = kind[0].toUpperCase() + kind.slice(1);
  if (title === 48) {
    const owner = title48Chapter(identifier);
    if (owner !== null && Object.hasOwn(TITLE_48_RESERVED_CHAPTERS, owner)) {
      return `${Kind} ${identifier} would be in Title 48 chapter ${owner} (${TITLE_48_RESERVED_CHAPTERS[owner]}), which is reserved: the CFR keeps its number but it has no text.`;
    }
  }
  let removed: string | null = null;
  let tree: Obj;
  try {
    if (kind === "section") {
      const {versions} = await allVersions(fetchFn, title, {section: identifier});
      const mine = versions.filter(v => v.identifier === identifier);
      const newest = latestVersions(mine).get(identifier);
      if (newest && newest.removed && String(newest.date || "") <= date) {
        const gone = String(newest.date);
        const before = mine.filter(v => !v.removed && String(v.date || "") < gone).map(v => String(v.date || "")).sort();
        removed = `Section ${identifier} was removed from Title ${title} on ${gone} (eCFR's version history).`;
        const last = dayBefore(gone);
        if (before.length && last >= ECFR_EARLIEST_DATE) {
          removed += ` Its last text, dated ${before[before.length - 1]}, can still be read: pass date='${last}'.`;
        } else if (before.length) {
          removed += " It existed in earlier versions; get_version_history lists them.";
        }
      } else if (mine.length) {
        return null;
      }
    }
    if (kind === "part" && title !== 48) return null;
    const scope: Record<string, string> = kind === "part" ? {chapter: title48Chapter(identifier)!} : {part: identifier.split(".")[0]};
    tree = await getJson(fetchFn, `/api/versioner/v1/structure/${date}/title-${title}.json`, scope);
  } catch (err) {
    if (err instanceof ToolError) return removed;
    throw err;
  }
  const node = reservedNode(tree, kind, identifier);
  const label = node ? String(node.label || node.identifier).split(/\s+/).filter(Boolean).join(" ") : "";
  if (removed) return removed + (node ? ` Its number is now reserved: eCFR lists '${label}'.` : "");
  if (!node) return null;
  return `${Kind} ${identifier} is reserved in Title ${title}: eCFR lists it under '${label}', with no text, as of ${date}.`;
}

/** A structure answer; after eCFR's "not found" for a part or subpart, the
 * reason whyMissing gives (reserved, or in a reserved chapter) when it has one. */
async function structureOrWhyMissing(fetchFn: FetchFn, title: number, date: string, params: Record<string, string>,
  subpart: string | null, part: string | null): Promise<Obj> {
  try {
    return await getJson(fetchFn, `/api/versioner/v1/structure/${date}/title-${title}.json`, params);
  } catch (err) {
    if (err instanceof NotFoundError && (subpart || part)) {
      const why = await whyMissing(fetchFn, title, date, null, subpart, part);
      if (why) throw new NotFoundError(why);
    }
    throw err;
  }
}

async function cfrContentLive(fetchFn: FetchFn, a: Obj, alternateTaken: string | null = null): Promise<Py> {
  const title = validateTitle(a.title_number);
  let date = validateDate(a.date, "date");
  checkCitedTitle(a.section, title, "section");
  checkCitedTitle(a.part, title, "part");
  checkCitedTitle(a.subpart, title, "subpart");
  const alternate = alternateNamed(a.section) ?? alternateTaken;
  const section = coerceCfrStr(a.section, "section", {stripPrefixes: true, stripCites: true, stripAlternates: true});
  const part = coerceCfrStr(a.part, "part", {stripPrefixes: true});
  const subpart = coerceCfrStr(a.subpart, "subpart", {stripPrefixes: true});
  const chapter = validateChapter(a.chapter, title);
  const appendix = coerceCfrStr(a.appendix, "appendix");
  const page = clamp(a.page, "page", 1, 10_000);
  if (title === 48 && chapter && !appendix) {
    if (section) checkTitle48Chapter(chapter, section);
    if (part) checkTitle48Chapter(chapter, part);
    if (subpart) checkTitle48Chapter(chapter, subpart);
  }
  if (!(section || part || subpart || chapter || appendix)) {
    throw new ToolError("get_cfr_content requires at least one of: section, subpart, part, chapter, appendix. Calling without any filter returns the entire title (often 20+ MB).");
  }
  if (!(section || part || subpart || appendix)) {
    throw new ToolError(
      "get_cfr_content cannot return an entire chapter in the hosted server (chapters can exceed 20 MB of XML). "
      + "Narrow the request with part=, subpart=, section=, or appendix= (use get_cfr_structure or list_parts_in_title to list parts in this chapter)."
    );
  }

  const latest = await resolveDateLive(fetchFn, title);
  const asked = date !== null && date > latest ? date : null;
  if (date === null || asked) date = latest;
  const notes = asked ? [laterDateNote(asked, latest, title)] : [];

  const path = `/api/versioner/v1/full/${date}/title-${title}.xml`;
  const params: Record<string, string> = {};
  if (chapter) params.chapter = chapter;
  if (part) params.part = part;
  if (subpart) params.subpart = subpart;
  if (section) params.section = section;
  if (appendix) params.appendix = appendix;

  // One section or appendix can't be narrowed: a too-large one says so, and where else to read it.
  const tooLarge = section ? oneUnitTooLargeMessage(title, "section", section)
    : appendix ? oneUnitTooLargeMessage(title, "appendix", appendix) : undefined;
  let xmlContent: string;
  try {
    xmlContent = await getXml(fetchFn, path, params, DEFAULT_TIMEOUT_MS, tooLarge);
  } catch (err) {
    if (appendix && err instanceof NotFoundError) {
      throw new ToolError(`${err.message} Appendix names must be eCFR's full name, like 'Appendix II to Part 200' (with part='200') or 'Appendix A to Chapter 2' (with chapter='2'); list_sections_in_part lists a part's appendices.`);
    }
    if (err instanceof NotFoundError) {
      const why = await whyMissing(fetchFn, title, date, section, subpart, part);
      if (why) throw new NotFoundError(why);
    }
    throw err;
  }

  if (a.raw_xml) {
    if (alternate && section) notes.push(alternateNoteLive(section, alternate, date, null));
    return addNote({date, title, xml: xmlContent}, ...notes) as Py;
  }

  const parsed = parseXmlToText(xmlContent, date);
  parsed.date = date;
  parsed.title = title;
  if (section) parsed.section = section;
  if (part) parsed.part = part;
  if (subpart) parsed.subpart = subpart;
  if (chapter) parsed.chapter = chapter;
  if (appendix) parsed.appendix = appendix;
  const narrower = Object.hasOwn(parsed, "sections")
    ? "To read one section instead, call get_cfr_content with section= set to an identifier from 'sections' (list_sections_in_part lists them all)."
    : section === "2.101" && title === 48 ? "For one FAR definition, find_far_definition returns just that term." : "";
  if (alternate && section) notes.push(alternateNoteLive(section, alternate, date, parsed));
  return addNote(paginate(parsed, page, narrower), ...notes) as Py;
}

async function getCfrContentLive(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  return await cfrContentLive(fetchFn, validateArgs("get_cfr_content", raw));
}

/** lookup_far_clause: one clause (section_id), or up to 10 (section_ids, src/batch.ts). */
async function lookupFarClauseLive(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const clauses = clauseList(validateArgs("lookup_far_clause", raw), raw);
  if (!clauses) return await lookupOneClauseLive(fetchFn, raw);
  return await lookupClauses(raw, clauses, args => lookupOneClauseLive(fetchFn, args), error => error instanceof NotFoundError);
}

async function lookupOneClauseLive(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("lookup_far_clause", raw);
  checkFarClauseTitle(a.section_id);
  const alternate = alternateNamed(a.section_id);
  const section = coerceCfrStr(a.section_id, "section_id", {stripPrefixes: true, stripCites: true, stripAlternates: true});
  if (!section) {
    throw new ToolError(`section_id is required. Pass a section like '15.305', '52.212-4' or '252.204-7012'. Common sections: ${COMMON_FAR_SECTIONS.slice(0, 5).join(", ")}.`);
  }
  const chapter = checkTitle48Chapter(validateChapter(a.chapter, 48), section);
  const date = validateDate(a.date, "date");
  return await cfrContentLive(fetchFn, {title_number: 48, date, chapter, section, page: a.page, part: null, subpart: null, appendix: null, raw_xml: false}, alternate);
}

const without = (node: Obj, key: string) => Object.fromEntries(Object.entries(node).filter(([k]) => k !== key));

function trimTree(node: Obj, depth: number): Obj {
  const out = without(node, "children");
  const children = asList(node.children).map(safeDict);
  if (!children.length) return out;
  if (depth <= 0) {
    out.children_omitted = children.length;
    return out;
  }
  out.children = children.map(c => trimTree(c, depth - 1));
  return out;
}

function trimBelow(node: Obj, anchor: string | null, depth: number): Obj {
  if (anchor === null || node.type === anchor) return trimTree(node, depth);
  const children = asList(node.children).map(safeDict);
  const out = without(node, "children");
  if (children.length) out.children = children.map(c => trimBelow(c, anchor, depth));
  return out;
}

async function getCfrStructureLive(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("get_cfr_structure", raw);
  const title = validateTitle(a.title_number);
  let date = validateDate(a.date, "date");
  checkCitedTitle(a.part, title, "part");
  checkCitedTitle(a.subpart, title, "subpart");
  const chapter = validateChapter(a.chapter, title);
  const subchapter = coerceCfrStr(a.subchapter, "subchapter", {maxlen: 8});
  const part = coerceCfrStr(a.part, "part", {stripPrefixes: true});
  const subpart = coerceCfrStr(a.subpart, "subpart", {stripPrefixes: true});
  const appendix = coerceCfrStr(a.appendix, "appendix");
  const depth = a.depth === null ? null : clamp(a.depth, "depth", 1, 10);
  if (subchapter && !chapter && title === 48) {
    throw new ToolError("subchapter needs chapter in Title 48: every chapter has its own subchapter A, B, ... (FAR subchapter A is chapter='1', DFARS subchapter A is chapter='2').");
  }
  if (title === 48 && chapter && !appendix) {
    if (part) checkTitle48Chapter(chapter, part);
    if (subpart) checkTitle48Chapter(chapter, subpart);
  }
  if (date === null) date = await resolveDateLive(fetchFn, title);

  const params: Record<string, string> = {};
  if (chapter) params.chapter = chapter;
  if (subchapter) params.subchapter = subchapter;
  if (part) params.part = part;
  if (subpart) params.subpart = subpart;

  let tree = await structureOrWhyMissing(fetchFn, title, date, params, subpart, part);
  if (appendix) {
    const found: Obj[] = [];
    const names: string[] = [];
    const look = (node: unknown) => {
      const n = safeDict(node);
      if (n.type === "appendix") {
        names.push(String(n.identifier));
        if (String(n.identifier).toLowerCase() === appendix.toLowerCase()) found.push(n);
      }
      for (const child of asList(n.children)) look(child);
    };
    look(tree);
    if (!found.length) {
      const listed = names.length ? ` Appendices here: ${names.slice(0, 20).join(", ")}.` : " Give the part or chapter the appendix belongs to.";
      throw new ToolError(`No appendix named ${repr(appendix)} in this structure.${listed}`);
    }
    tree = {...found[0]};
  }

  let result: Obj = {...tree, date};
  const anchor = subpart ? "subpart" : part ? "part" : subchapter ? "subchapter" : chapter ? "chapter" : null;
  if (depth !== null) {
    result = trimBelow(result, anchor, depth);
  } else if (sizeOf(result) > PAGE_CHARS) {
    const full = sizeOf(result);
    let level = 6;
    let trimmed = result;
    for (; level >= 1; level--) {
      trimmed = trimBelow(result, anchor, level);
      if (sizeOf(trimmed) <= PAGE_CHARS || level === 1) break;
    }
    result = trimmed;
    result.note = `The full tree is about ${group(String(full))} characters, too long to send at once, so levels below depth ${level} are left out (see children_omitted). Ask for a part or subpart to see its sections.`;
  }
  return result as Py;
}

async function getAncestryLive(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("get_ancestry", raw);
  const title = validateTitle(a.title_number);
  let date = validateDate(a.date, "date");
  checkCitedTitle(a.section, title, "section");
  checkCitedTitle(a.part, title, "part");
  checkCitedTitle(a.subpart, title, "subpart");
  const part = coerceCfrStr(a.part, "part", {stripPrefixes: true});
  const section = coerceCfrStr(a.section, "section", {stripPrefixes: true, stripCites: true});
  const appendix = coerceCfrStr(a.appendix, "appendix");
  const subpart = coerceCfrStr(a.subpart, "subpart", {stripPrefixes: true});
  if (date === null) date = await resolveDateLive(fetchFn, title);

  const params: Record<string, string> = {};
  if (part) params.part = part;
  if (section) params.section = section;
  if (appendix) params.appendix = appendix;
  if (subpart) params.subpart = subpart;

  const result = await getJson(fetchFn, `/api/versioner/v1/ancestry/${date}/title-${title}.json`, params);
  return {...result, date} as Py;
}

async function listSectionsInPartLive(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("list_sections_in_part", raw);
  const title = validateTitle(a.title_number);
  checkCitedTitle(a.part_number, title, "part_number");
  checkCitedTitle(a.subpart, title, "subpart");
  const part = coerceCfrStr(a.part_number, "part_number", {stripPrefixes: true});
  if (!part) throw new ToolError("part_number is required. Pass something like '15' or '252'.");
  const chapter = validateChapter(a.chapter, title);
  const subpart = coerceCfrStr(a.subpart, "subpart", {stripPrefixes: true});
  let date = validateDate(a.date, "date");
  const page = clamp(a.page, "page", 1, 1000);
  const detail: boolean = a.detail;
  if (date === null) date = await resolveDateLive(fetchFn, title);

  const params: Record<string, string> = {part};
  if (chapter) params.chapter = chapter;
  if (subpart) params.subpart = subpart;
  const structure = await structureOrWhyMissing(fetchFn, title, date, params, subpart, part);

  const entries: Obj[] = [];
  const subparts: Obj[] = [];
  let foundChapter: string | null = null;
  const walk = (node: unknown, current: Obj | null) => {
    const n = safeDict(node);
    if (n.type === "chapter" && foundChapter === null && n.identifier !== undefined && n.identifier !== null) {
      foundChapter = String(n.identifier);
    }
    if (n.type === "subpart") {
      current = {identifier: n.identifier ?? null, heading: n.label_description ?? null, section_count: 0};
      subparts.push(current);
    }
    if (n.type === "section" || n.type === "appendix") {
      const item: Obj = {identifier: n.identifier ?? null, heading: n.label_description ?? null};
      if (n.type === "appendix") item.type = "appendix";
      if (truthy(n.reserved)) item.reserved = true;
      if (detail) for (const k of ["label", "size", "received_on"]) item[k] = n[k] ?? null;
      entries.push(item);
      if (current !== null) {
        current.section_count += 1;
        if (!Object.hasOwn(current, "first_section")) current.first_section = item.identifier;
        current.last_section = item.identifier;
      }
      return;
    }
    for (const child of asList(n.children)) walk(child, current);
  };
  walk(structure, null);
  if (chapter && foundChapter !== null && foundChapter !== chapter) {
    throw new ToolError(`Part ${part} is in chapter ${foundChapter}, not chapter ${chapter}. Leave chapter out; the part number is enough.`);
  }
  const result: Obj = {
    title,
    chapter: foundChapter ?? chapter,
    part,
    date,
    section_count: entries.filter(e => e.type !== "appendix").length,
    appendix_count: entries.filter(e => e.type === "appendix").length,
  };
  if (subpart) result.subpart = subpart;
  if (subparts.length) result.subparts = subparts;
  result.sections = entries;
  if (sizeOf(result) <= PAGE_CHARS) {
    if (page !== 1) throw new ToolError(`This list fits on one page; page=${page} does not exist.`);
    return result as Py;
  }
  const budget = PAGE_CHARS - sizeOf({...result, sections: []}) - 600;
  const pages: Obj[][] = [[]];
  let used = 0;
  for (const item of entries) {
    const cost = sizeOf(item, 2) + 2;
    if (pages[pages.length - 1].length && used + cost > budget) {
      pages.push([]);
      used = 0;
    }
    pages[pages.length - 1].push(item);
    used += cost;
  }
  if (page > pages.length) throw new ToolError(`page=${page} does not exist; this list has ${pages.length} pages.`);
  const shown = pages[page - 1];
  result.sections = shown;
  result.page = page;
  result.total_pages = pages.length;
  result.page_note = `This list is too long to send at once, so it comes in ${pages.length} pages. `
    + `This is page ${page} of ${pages.length} (${shown[0].identifier} to ${shown[shown.length - 1].identifier}).`
    + (page < pages.length ? ` Call again with page=${page + 1} for the rest.` : "")
    + " subpart= lists one subpart.";
  return result as Py;
}

const REF_KEYS = ["title", "subtitle", "chapter", "subchapter", "part"];

function refsWithChildren(agency: Obj): Obj[] {
  const refs: Obj[] = [];
  const seen = new Set<string>();
  const walk = (a: Obj) => {
    for (const item of asList(a.cfr_references)) {
      const r = safeDict(item);
      const id = JSON.stringify(REF_KEYS.map(k => r[k] ?? null));
      if (seen.has(id)) continue;
      seen.add(id);
      refs.push(r);
    }
    for (const child of asList(a.children)) walk(safeDict(child));
  };
  walk(agency);
  return refs;
}

async function listAgenciesLive(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("list_agencies", raw);
  const data = await getJson(fetchFn, "/api/admin/v1/agencies.json");
  const agencies = asList(data.agencies);
  if (!a.summary_only) return {agencies, count: agencies.length} as Py;
  const summarized = agencies.map(item => {
    const agency = safeDict(item);
    return {
      name: agency.name ?? null,
      short_name: agency.short_name ?? null,
      slug: agency.slug ?? null,
      cfr_references: refsWithChildren(agency).map(r =>
        Object.fromEntries(REF_KEYS.filter(k => (r[k] ?? null) !== null || k === "title" || k === "chapter").map(k => [k, r[k] ?? null]))),
      child_count: asList(agency.children).length,
    };
  });
  return {agencies: summarized, count: summarized.length, summary_only: true} as Py;
}

async function definedElsewhere(fetchFn: FetchFn, query: string, date: string, chapter = "1"): Promise<Obj[]> {
  const data = await getJson(fetchFn, "/api/search/v1/results", {
    query: `"${query}" means`,
    "hierarchy[title]": "48",
    "hierarchy[chapter]": chapter,
    date,
    per_page: "20",
  });
  const newest = new Map<string, Obj>();
  for (const rawRow of asList(data.results)) {
    const row = {...safeDict(rawRow)};
    if (row.headings !== undefined) row.headings = plainHeadings(row.headings);
    const section = safeDict(row.hierarchy).section;
    if (!section || section === "2.101") continue;
    const kept = newest.get(section);
    if (!kept || String(row.starts_on || "") > String(kept.starts_on || "")) newest.set(section, row);
  }
  const ordered = [...newest.entries()].sort(([, a], [, b]) => {
    const aHas = String(safeDict(a.headings).section || "").toLowerCase().includes("definition") ? 0 : 1;
    const bHas = String(safeDict(b.headings).section || "").toLowerCase().includes("definition") ? 0 : 1;
    return aHas - bHas;
  });
  const out: Obj[] = [];
  let read = 0;
  for (const [section, row] of ordered) {
    const entry: Obj = {section, heading: safeDict(row.headings).section ?? null};
    if (chapter !== "1") entry.chapter = chapter;
    if (read < 3) {
      read++;
      let xml: string | null = null;
      try {
        xml = await getXml(fetchFn, `/api/versioner/v1/full/${date}/title-48.xml`, {section});
      } catch (err) {
        if (!(err instanceof NotFoundError)) throw err;
        xml = null;
        entry.note = `not in force on ${date}`;
      }
      if (xml !== null) {
        const block = definingBlock(parseXmlToText(xml, date).paragraphs ?? [], query);
        if (block) entry.definition = block;
        else entry.note = "uses the phrase, but no defining paragraph was found";
      }
    } else {
      entry.note = "not read; only the first three matches are checked";
    }
    out.push(entry);
    if (out.length >= 8) break;
  }
  out.sort((a, b) => (Object.hasOwn(a, "definition") ? 0 : 1) - (Object.hasOwn(b, "definition") ? 0 : 1));
  return out;
}

async function findFarDefinitionLive(fetchFn: FetchFn, raw: Record<string, unknown>): Promise<Py> {
  const a = validateArgs("find_far_definition", raw);
  let term = stripOrNone(a.term);
  if (term === null) throw new ToolError("term is required and cannot be empty or whitespace-only.");
  if (cpLen(term) < 3) {
    throw new ToolError(`term must be at least 3 characters (got ${cpLen(term)}). Short terms match too broadly and return junk.`);
  }
  term = clampStrLen(term, "term", 100);
  const maxMatches = clamp(a.max_matches, "max_matches", 1, 100);
  let date = validateDate(a.date, "date");
  const cleaned = cleanQuery(term);
  if (!cleaned || !key(cleaned)) throw new ToolError(`term=${repr(a.term)} has no words left to look up.`);
  if (date === null) date = await resolveDateLive(fetchFn, 48);

  const xml = await getXml(fetchFn, `/api/versioner/v1/full/${date}/title-48.xml`, {section: "2.101"});
  const paragraphs: string[] = parseXmlToText(xml, date).paragraphs ?? [];
  const found = find(paragraphs, term);
  const room = Math.max(0, maxMatches - found.definitions.length);
  const matches = [...found.definitions, ...found.mentions.slice(0, room)];

  const result: Obj = {
    section: "2.101",
    date,
    search_term: term,
    definition_count: found.definitions.length,
    match_count: matches.length,
    total_matches: found.definitions.length + found.mentions.length,
    truncated: found.mentions.length > room,
    max_matches: maxMatches,
    matches,
    total_paragraphs: paragraphs.length,
  };
  if (found.definitions.length) {
    result.note = "Matches with kind='definition' come first and are complete: the defining paragraph and every paragraph under it. kind='mention' entries are other definitions that use the term.";
    return result as Py;
  }

  result.did_you_mean = found.did_you_mean;
  let elsewhere = await definedElsewhere(fetchFn, found.query, date, "1");
  if (!elsewhere.some(e => e.definition)) {
    const dfars = await definedElsewhere(fetchFn, found.query, date, "2");
    if (dfars.some(e => e.definition)) elsewhere = [...dfars, ...elsewhere];
  }
  result.defined_elsewhere = elsewhere;
  if (elsewhere.some(e => e.definition && e.chapter === "2")) {
    result.note = `No matching FAR definition was found for '${found.query}'; the DFARS (Title 48 chapter 2) defines it: see defined_elsewhere (section, heading and the definition text).`;
  } else if (elsewhere.some(e => e.definition)) {
    result.note = `No matching FAR 2.101 definition was found for '${found.query}'. It is defined elsewhere in the FAR: see defined_elsewhere (section, heading and the definition text).`;
  } else if (elsewhere.length) {
    result.note = `No matching FAR 2.101 definition was found for '${found.query}'. These FAR sections use the phrase near 'means' but no definition paragraph was confirmed; read them with lookup_far_clause.`;
  } else {
    result.note = `No matching definition was found for '${found.query}' in FAR 2.101 or the searched FAR (chapter 1) and DFARS (chapter 2) sections. For another agency supplement, try search_cfr with query='"${found.query}" means', title=48 and that chapter.`
      + (found.did_you_mean.length ? ` Close 2.101 terms: ${found.did_you_mean.join(", ")}.` : "");
  }
  return result as Py;
}

const LIVE_HANDLERS: Record<string, (fetchFn: FetchFn, args: Record<string, unknown>) => Promise<Py>> = {
  search_cfr: searchCfr,
  get_version_history: getVersionHistory,
  find_recent_changes: findRecentChanges,
  get_corrections: getCorrections,
  compare_versions: compareVersions,
  get_latest_date: getLatestDateLive,
  get_cfr_content: getCfrContentLive,
  lookup_far_clause: lookupFarClauseLive,
  get_cfr_structure: getCfrStructureLive,
  get_ancestry: getAncestryLive,
  list_sections_in_part: listSectionsInPartLive,
  list_agencies: listAgenciesLive,
  find_far_definition: findFarDefinitionLive,
};

const textResult = (text: string, isError: boolean) => ({content: [{text, type: "text"}], isError});

/** eCFR's HTTP status behind a failed tool result (for X-1102tools-Upstream-Status). */
export const upstreamStatusOf = new WeakMap<object, number>();

/** Execute any of the 13 eCFR tools directly against https://www.ecfr.gov/api/... */
export async function callLiveTool(name: string, args: Record<string, unknown>, fetchFn: FetchFn = fetch): Promise<Record<string, Py>> {
  const handler = Object.hasOwn(LIVE_HANDLERS, name) ? LIVE_HANDLERS[name] : undefined;
  if (!handler) return textResult(unknownToolMessage(name), true);
  try {
    const data = await handler(fetchFn, args);
    const text = dumps(data, 2);
    return {content: [{text, type: "text"}], isError: false, structuredContent: data};
  } catch (error) {
    if (error instanceof ToolError) {
      const result = textResult(`Error executing tool ${name}: ${error.message}`, true);
      const status = error instanceof UpstreamError ? error.status : error instanceof NotFoundError ? 404 : null;
      if (status !== null) upstreamStatusOf.set(result, status);
      return result;
    }
    const reason = error instanceof Error ? error.name : "Error";
    console.log(JSON.stringify({event: "live_tool_internal_error", tool: name, reason}));
    return textResult(`Error executing tool ${name}: ${UNEXPECTED_MESSAGE}`, true);
  }
}

function decorateModern(result: Record<string, Py>): Record<string, Py> {
  const out: Record<string, Py> = {};
  for (const key of Object.keys(result).sort()) out[key] = result[key];
  out._meta = {[SERVER_INFO_KEY]: {...SERVER_INFO}};
  return out;
}

/** Backend implementation that calls eCFR's public API directly from the Worker. */
export function makeLiveBackend(defaultFetch: FetchFn = fetch) {
  return async (request: Request, body: ArrayBuffer | null, env: {LIVE_FETCH?: FetchFn}): Promise<Response> => {
    const fetchFn = env.LIVE_FETCH ?? defaultFetch;
    const message = parseJson(new TextDecoder("utf-8", {fatal: true}).decode(body!)) as Obj;
    const params = safeDict(message.params);
    const name = String(params.name ?? "");
    const args = safeDict(params.arguments);
    const toolResult = await callLiveTool(name, args, fetchFn);
    const version = request.headers.get("MCP-Protocol-Version");
    const isModern = version !== null && !HANDSHAKE_VERSIONS.includes(version);
    const payload = isModern
      ? dumpsPython({jsonrpc: "2.0", id: message.id as Py, result: decorateModern({...toolResult, resultType: "complete"})})
      : dumps({jsonrpc: "2.0", id: message.id as Py, result: toolResult});
    const upstream = upstreamStatusOf.get(toolResult);
    return new Response(payload, {
      status: 200,
      headers: {"Content-Type": "application/json", "X-1102tools-Backend": "live",
        ...(upstream !== undefined ? {"X-1102tools-Upstream-Status": String(upstream)} : {})},
    });
  };
}
