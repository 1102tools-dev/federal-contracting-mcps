import {agencyListPredicate, ftsQuery, MAX_AGENCY_LIST, resolveAgencyTerms, splitAgencyList, loadingMarkerFresh, notArchivedOnSamClause, NOTICE_TYPES, SET_ASIDE_CODES, solicitationMatchSql, solicitationNumberForms, type Database} from "./tools.ts";
import {EXPLORER_FTS, explorerCorsHeaders, openOnlyClause} from "./explorer-api.ts";
import {sendSesEmail, SesError, sesMaybeSent, sesRetryable, sesThrottled, type SesCredentials, type SesSender} from "./ses.ts";
import type {Statement} from "./public-types.ts";
import {exactCount, type CounterNamespace} from "../../shared/edge.ts";
import {isSnsUrl, verifySnsMessage, type SnsMessage} from "./sns.ts";

const FROM_ADDRESS = "\"SAM.gov Explorer by 1102tools\" <noreply@1102tools.com>";
const EXPLORER_URL = "https://1102tools.com/sam-explorer";
const API_ORIGIN = "https://sam.1102tools.com";
const TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify";
const CONFIRM_SUBJECT = "Confirm your SAM.gov Explorer alert";

const MAX_ALERTS_PER_EMAIL = 10;
/** Notices listed per alert in one digest; the rest are counted and linked. */
const MAX_SHOWN_PER_ALERT = 15;
/** Notices read per alert per night. All unsent ones are recorded as sent. */
const MATCH_FETCH_LIMIT = 200;
const PENDING_TTL_MS = 7 * 86400_000;
const MANAGE_TTL_MS = 90 * 86400_000;
const DAY_MS = 86400_000;
/** Confirmation emails per address and filter, per address, and in total, per 24 hours.
 *  "Per address" means per budget key (see budgetKey): plus-tags and Gmail dots share one budget. */
const CONFIRMS_PER_FILTER_PER_DAY = 1;
const CONFIRMS_PER_EMAIL_PER_DAY = 3; // an address with no confirmed alert yet
const CONFIRMS_PER_CONFIRMED_EMAIL_PER_DAY = 10; // an address that has confirmed at least one
/** All confirmations in 24 hours. The last CONFIRMS_GLOBAL_RESERVED are kept
 *  for addresses that already have a confirmed alert. */
const CONFIRMS_GLOBAL_PER_DAY = 5_000;
const CONFIRMS_GLOBAL_RESERVED = 500;
/** Confirmations per client IP per US Eastern day. */
const CONFIRMS_PER_IP_PER_DAY = 100; // offices share a few public addresses
/** Subscribe POSTs per client IP per minute, counted exactly (aligned with ALERT_SUBSCRIBE_LIMITER). */
const SUBSCRIBES_PER_IP_PER_MINUTE = 5;
const IP_SENDS_KEEP_MS = 48 * 3600_000;
const MAX_BODY_CHARS = 10_000;
const GLOBAL_CAP_MESSAGE = "Too many alert signups today. Try again tomorrow.";
const IP_DAY_CAP_MESSAGE = "Too many alert signups from this connection today. Try again tomorrow.";
const IP_MINUTE_MESSAGE = "Too many alert requests from this connection. Wait a minute, then try again.";

// Nightly run budgets. D1 allows 1,000 queries per invocation (a batch is one)
// and a scheduled handler 15 minutes of wall time.
const RUN_MAX_QUERIES = 800;
const RUN_MAX_MS = 12 * 60_000;
const RUN_LEASE_MS = 14 * 60_000;
const RUN_MAX_ATTEMPTS = 3;
const RUN_PAGE_ROWS = 500;
const SEND_GAP_MS = 100; // about 10 sends a second at most
const THROTTLE_STOP_AFTER = 3;
const SEND_FAILURE_NIGHTS = 3;
/** A pass stops when its first BREAKER_STOP_SENDS answered sends were all
 *  refused: nothing is getting through. */
const BREAKER_STOP_SENDS = 6;
/** At the end of a pass with at least this many answered sends, refusals
 *  are not counted against anyone if more than half were refused. */
const BREAKER_MIN_SENDS = 3;
const SENT_DEDUPE_DAYS = 45;
const CONFIRM_SENDS_KEEP_MS = 48 * 3600_000;
const SQL_CHUNK = 90; // D1 allows 100 bound parameters per statement

const EMAIL_RE = /^[a-z0-9](?:[a-z0-9._%+-]{0,62}[a-z0-9])?@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
/** US states, DC, territories and the military "states" (AA, AE, AP) SAM.gov uses for office addresses. */
const STATE_CODES = new Set([
  "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
  "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
  "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC", "PR", "VI", "GU", "AS", "MP", "AA", "AE", "AP",
]);
const NAICS_RE = /^\d{2,6}$/;
const NOTICE_ID_RE = /^[0-9a-f]{32}$/i;
const SOL_TOKEN_RE = /^[A-Za-z0-9][A-Za-z0-9/_.-]{2,63}$/;
// Control characters (C0, DEL, C1), line and paragraph separators, and the
// invisible zero-width and bidi formatting characters.
const CONTROL_RE = /[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]/;
const CONTROL_RE_G = /[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]+/g;
const LETTER_OR_DIGIT_RE = /[\p{L}\p{N}]/u;
const URL_RE = /https?:\/\/|www\./i;
/** Filter keys the API accepts under two spellings; each filter may be sent once. */
const FILTER_ALIASES: [string, string][] = [
  ["naics", "naics_codes"], ["setAside", "set_aside_codes"], ["noticeType", "notice_types"],
  ["officeState", "office_state"], ["open_only", "openOnly"],
];
const SET_ASIDE_WITH_UNSPEC = [...SET_ASIDE_CODES, "(Unspecified)"];
const FILTER_KEYS = new Set([
  "keywords", "agency", "naics", "naics_codes", "noticeType", "notice_types",
  "setAside", "set_aside_codes", "officeState", "office_state", "open_only", "openOnly",
]);

const enc = new TextEncoder();

type Limiter = {limit(options: {key: string}): Promise<{success: boolean}>};

export interface AlertsEnv {
  DB: Database;
  ALERTS_DB?: Database;
  AWS_SES_ACCESS_KEY_ID?: string;
  AWS_SES_SECRET_ACCESS_KEY?: string;
  ALERTS_SIGNING_SECRET?: string;
  /** When set, /subscribe requires a Turnstile token and verifies it. */
  TURNSTILE_SECRET_KEY?: string;
  /** Approximate per-IP cap on POST /subscribe (per colo). Skipped when the binding is absent. */
  ALERT_SUBSCRIBE_LIMITER?: Limiter;
  /** Exact per-minute counts (deploy/shared/rate-counter.ts). When absent or
   *  unreachable, the per-IP minute limit is read from D1 instead. */
  RATE_COUNTER?: CounterNamespace;
  /** SES configuration set sent as ConfigurationSetName on every email. */
  SES_CONFIGURATION_SET?: string;
  /** The SNS topic SES publishes bounce and complaint events to; /ses-events
   *  refuses every message from any other topic, and all messages when unset. */
  SES_EVENTS_TOPIC_ARN?: string;
}

/** Seams for tests; production passes nothing. */
export interface AlertDeps {
  send?: SesSender;
  sleep?: (ms: number) => Promise<void>;
  /** D1 query budget for one nightly invocation. */
  maxQueries?: number;
  /** Wall-time budget for one nightly invocation, in ms. */
  maxMs?: number;
  /** Fetches an SNS signing certificate (PEM text) or a SubscribeURL. */
  snsFetch?: (url: string) => Promise<Response>;
}

export interface AlertFilters {
  keywords?: string;
  agency?: string;
  naics_codes?: string[];
  notice_types?: string[];
  set_aside_codes?: string[];
  office_state?: string;
  open_only?: boolean;
}

interface AlertRow {
  id: string;
  email: string;
  filter_hash: string;
  filters_json: string;
  summary: string;
  status: string;
  created_at: string;
  confirmed_at: string | null;
  last_sent_file_date: string | null;
  last_sent_at: string | null;
  send_failures: number | null;
  /** 1 once a nightly run has handled this alert; the first run uses no overlap day. */
  first_run_done?: number | null;
}

interface MatchedNotice {
  notice_id: string;
  title: string;
  solicitation_number: string | null;
  department: string | null;
  sub_tier: string | null;
  office: string | null;
  notice_type: string | null;
  naics_code: string | null;
  set_aside_code: string | null;
  posted_date: string | null;
  response_deadline: string | null;
  office_state: string | null;
  award_amount?: number | null;
  awardee?: string | null;
}

interface DigestSection {
  alert: AlertRow;
  filters: AlertFilters;
  /** The newest unsent notices, at most MAX_SHOWN_PER_ALERT. */
  notices: MatchedNotice[];
  /** Every unsent notice read for this alert tonight. */
  total: number;
  /** The nightly read hit its limit, so the real total may be higher. */
  capped: boolean;
  /** First posted date in tonight's window, for the "plus N more" link. */
  since?: string;
}

export interface NightlyResult {
  skipped?: string;
  fileDate?: string;
  usersEmailed: number;
  alertsMatched: number;
  errors: number;
  /** False when work remains and a later tick will resume it. */
  complete?: boolean;
}

function esc(s: unknown): string {
  return String(s ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[c] as string));
}

function b64urlEncode(bytes: Uint8Array): string {
  let bin = "";
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function b64urlDecode(str: string): Uint8Array | null {
  try {
    const padded = str.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((str.length + 3) % 4);
    const bin = atob(padded);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  } catch {
    return null;
  }
}

export async function signToken(payload: Record<string, unknown>, secret: string): Promise<string> {
  const data = b64urlEncode(enc.encode(JSON.stringify(payload)));
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), {name: "HMAC", hash: "SHA-256"}, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(data));
  return `${data}.${b64urlEncode(new Uint8Array(sig))}`;
}

/** requireExp: confirm and manage links must carry an unexpired `exp`.
 *  Unsubscribe links never expire, so any `exp` on them is ignored. */
async function verifyToken<T extends Record<string, unknown>>(token: string | null, secret: string, requireExp: boolean): Promise<T | null> {
  if (!token || !token.includes(".")) return null;
  const [data, sig] = token.split(".", 2);
  if (!data || !sig) return null;
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), {name: "HMAC", hash: "SHA-256"}, false, ["verify"]);
  const sigBytes = b64urlDecode(sig);
  if (!sigBytes) return null;
  const ok = await crypto.subtle.verify("HMAC", key, sigBytes as BufferSource, enc.encode(data));
  if (!ok) return null;
  const raw = b64urlDecode(data);
  if (!raw) return null;
  try {
    const parsed = JSON.parse(new TextDecoder().decode(raw)) as T & {exp?: unknown};
    if (!parsed || typeof parsed !== "object") return null;
    if (requireExp && (typeof parsed.exp !== "number" || Date.now() > parsed.exp)) return null;
    return parsed;
  } catch {
    return null;
  }
}

async function sha256Hex(str: string): Promise<string> {
  const buf = await crypto.subtle.digest("SHA-256", enc.encode(str));
  return [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, "0")).join("");
}

/** The daily per-IP budget key: the IP hashed with a salt derived from the
 *  signing secret and the US Eastern date, so a stored key can't be matched
 *  to an IP, and keys from different days can't be linked. */
export async function ipDayKey(secret: string, ip: string, at: Date = new Date()): Promise<string> {
  const salt = await sha256Hex(`alerts-ip-salt:${secret}:${easternDay(at)}`);
  return sha256Hex(`${salt}:${ip}`);
}

/** Rows for one budget key. Binds [budgetKey, email, budgetKey, email]: a
 *  row written before budget keys existed (budget_key NULL) counts its stored
 *  address (always lower case) as its key. */
const KEY_MATCH = "(budget_key IN (?, ?) OR (budget_key IS NULL AND email IN (?, ?)))";

/** load_status values are stored as JSON text, so the date arrives as
 *  `"2026-12-11"` with the quote marks. Returns a bare YYYY-MM-DD or null. */
export function parseFileDate(value: string | null | undefined): string | null {
  if (typeof value !== "string" || !value) return null;
  let parsed: unknown = value;
  try { parsed = JSON.parse(value); } catch { parsed = value; }
  if (typeof parsed !== "string") return null;
  const text = parsed.trim().replace(/^"+|"+$/g, "");
  return DATE_RE.test(text) ? text : null;
}

/** A stored watermark, with the quote marks early rows were saved with removed. */
function cleanWatermark(value: string | null | undefined): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim().replace(/^"+|"+$/g, "");
  return DATE_RE.test(text) ? text : null;
}

function minusDays(date: string, days: number): string {
  return new Date(Date.parse(`${date}T00:00:00Z`) - days * DAY_MS).toISOString().slice(0, 10);
}

function changesOf(result: unknown): number {
  return Number((result as {meta?: {changes?: number}} | undefined)?.meta?.changes ?? 0);
}

async function runBatch(db: Database, statements: Statement[]): Promise<{results: unknown[]}[]> {
  if (!statements.length) return [];
  if (db.batch) return db.batch(statements);
  const out: {results: unknown[]}[] = [];
  for (const statement of statements) out.push(await statement.all());
  return out;
}

function chunk<T>(items: T[], size: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size));
  return out;
}

const marks = (n: number) => Array.from({length: n}, () => "?").join(", ");

// ---------- daily counts (alert_stats) ----------

/** signups: confirmation emails SES accepted (a re-sent confirmation counts again).
 *  confirmed: alerts activated. removed: confirmed alerts deleted (unsubscribe,
 *  manage page, dead address); pending rows never count. expired: pending
 *  alerts never confirmed within 7 days. refused_cap: sign-ups refused because
 *  the global daily confirmation cap was reached. bounced / complained:
 *  addresses removed and blocked after a permanent bounce or a complaint. digests, notices, send_errors:
 *  nightly sends. */
export type AlertMetric = "signups" | "confirmed" | "removed" | "expired" | "refused_cap" | "bounced" | "complained" | "digests" | "notices" | "send_errors";

const EASTERN_DAY = new Intl.DateTimeFormat("en-CA", {timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit"});

/** The US Eastern calendar date (YYYY-MM-DD) at the given moment. */
export function easternDay(at: Date = new Date()): string {
  const parts = Object.fromEntries(EASTERN_DAY.formatToParts(at).map(p => [p.type, p.value]));
  return `${parts.year}-${parts.month}-${parts.day}`;
}

const STAT_UPSERT = "ON CONFLICT(day, metric) DO UPDATE SET n = n + excluded.n";

/** Adds n to today's count for a metric. Counts only: no address, no filter. */
function statStatement(db: Database, metric: AlertMetric, n: number): Statement {
  return db.prepare(`INSERT INTO alert_stats (day, metric, n) VALUES (?, ?, ?) ${STAT_UPSERT}`).bind(easternDay(), metric, n);
}

/** Runs a write with its counts in one batch. Counts must never fail the
 *  write they ride with: if the batch fails, the write is run again without them. */
async function batchWithStats(db: Database, essential: () => Statement[], stats: () => Statement[]): Promise<{results: unknown[]}[]> {
  const extra = stats();
  if (!extra.length) return runBatch(db, essential());
  try {
    return await runBatch(db, [...essential(), ...extra]);
  } catch {
    console.log(JSON.stringify({event: "alert_stats_write_failed"}));
    return runBatch(db, essential());
  }
}

/** A count with no write to ride with. Never throws. */
async function recordStat(db: Database, metric: AlertMetric, n: number): Promise<void> {
  try {
    await statStatement(db, metric, n).all();
  } catch {
    console.log(JSON.stringify({event: "alert_stats_write_failed"}));
  }
}

function getSesCreds(env: AlertsEnv): SesCredentials | null {
  if (!env.AWS_SES_ACCESS_KEY_ID || !env.AWS_SES_SECRET_ACCESS_KEY) return null;
  return {
    accessKeyId: env.AWS_SES_ACCESS_KEY_ID,
    secretAccessKey: env.AWS_SES_SECRET_ACCESS_KEY,
    region: "us-east-2",
    ...(env.SES_CONFIGURATION_SET ? {configurationSet: env.SES_CONFIGURATION_SET} : {}),
  };
}

function alertCorsHeaders(request: Request): Record<string, string> {
  const base = explorerCorsHeaders(request);
  return {
    ...base,
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  };
}

/** Adds the alert CORS headers to a response built elsewhere (the shared
 *  rate-limit 429), so the Explorer page can read it. */
export function withAlertCors(request: Request, response: Response): Response {
  const headers = new Headers(response.headers);
  for (const [name, value] of Object.entries(alertCorsHeaders(request))) headers.set(name, value);
  return new Response(response.body, {status: response.status, statusText: response.statusText, headers});
}

/** True when the request names an Origin the Explorer API does not allow. */
function foreignOrigin(request: Request): boolean {
  if (request.headers.get("Origin") === null) return false;
  return !explorerCorsHeaders(request)["Access-Control-Allow-Origin"];
}

function jsonResp(body: unknown, request: Request, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...alertCorsHeaders(request),
    },
  });
}

const PAGE_HEADERS: Record<string, string> = {
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "X-Robots-Tag": "noindex",
  "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
};

function htmlPage(title: string, heading: string, bodyHtml: string, status = 200): Response {
  const html = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>${esc(title)} | 1102tools</title>
<style>
  :root{--bg:#fcfdfb;--raised:#f1f5f1;--card:#fff;--line:#dbe4de;--text:#172f2a;--muted:#526961;--green:#007a59;--mono:ui-monospace,SFMono-Regular,Consolas,monospace;--sans:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font:15px/1.6 var(--sans);padding:36px 20px}
  .box{max-width:580px;margin:0 auto;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:28px 28px 24px}
  .brand{font:600 17px/1 var(--mono);letter-spacing:-0.5px;text-decoration:none;color:var(--text);display:inline-block;margin-bottom:18px}
  .brand span{color:var(--green)}
  h1{font-size:24px;line-height:1.2;letter-spacing:-0.03em;margin:0 0 12px}
  p{margin:0 0 14px;color:var(--muted)}
  .pill{display:inline-block;background:#e4f2eb;color:#0d5a42;border:1px solid #b6d8c6;border-radius:6px;padding:6px 10px;font:600 13px/1.4 var(--sans);margin:4px 0 16px}
  .actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:20px}
  .btn{display:inline-flex;align-items:center;justify-content:center;padding:10px 16px;border-radius:6px;font:600 13.5px/1 var(--sans);text-decoration:none;border:1px solid var(--line);background:#fff;color:var(--text);cursor:pointer}
  .btn-primary{background:var(--green);border-color:var(--green);color:#fff}
  .btn-primary:hover{background:#056648}
  .btn-danger{color:#a8322e;border-color:#e3b2af;background:#fff}
  .btn-danger:hover{background:#fbeeee}
  .alert-list{list-style:none;padding:0;margin:16px 0;display:grid;gap:10px}
  .alert-item{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 14px;background:var(--raised);border:1px solid var(--line);border-radius:8px}
  .alert-meta{font:11px/1.4 var(--mono);color:var(--muted);margin-top:3px}
  .alert-sum{font-weight:600;color:var(--text);font-size:14px;overflow-wrap:anywhere}
  .btn-sm{padding:7px 11px;font-size:12px}
  .foot{margin-top:22px;padding-top:14px;border-top:1px solid var(--line);font-size:12px;color:var(--muted)}
</style>
</head>
<body>
  <div class="box">
    <a class="brand" href="${EXPLORER_URL}">1102<span>tools</span></a>
    <h1>${esc(heading)}</h1>
    ${bodyHtml}
    <div class="foot">SAM.gov Explorer by 1102tools · Free, no-login federal contract opportunity alerts.</div>
  </div>
</body>
</html>`;
  return new Response(html, {status, headers: {"Content-Type": "text/html; charset=utf-8", ...PAGE_HEADERS}});
}

const EXPLORER_BUTTON = `<div class="actions"><a class="btn btn-primary" href="${EXPLORER_URL}">Open SAM.gov Explorer</a></div>`;

function invalidConfirmPage(): Response {
  return htmlPage("Invalid link", "Confirmation link expired or invalid", `<p>This confirmation link is no longer valid. Head back to SAM.gov Explorer to set a fresh alert.</p>${EXPLORER_BUTTON}`, 400);
}

function cleanText(value: string, label: string, max: number, lenient: boolean): string {
  let text = value;
  if (CONTROL_RE.test(text)) {
    if (!lenient) throw new Error(`${label} can't contain line breaks, control characters or invisible formatting characters.`);
    text = text.replace(CONTROL_RE_G, " ");
  }
  text = text.replace(/\s+/g, " ").trim();
  if (text.length > max) {
    if (!lenient) throw new Error(`${label} must be ${max} characters or fewer.`);
    text = text.slice(0, max).trim();
  }
  if (text && !lenient) {
    if (!LETTER_OR_DIGIT_RE.test(text)) throw new Error(`${label} must include at least one letter or number.`);
    if (URL_RE.test(text)) throw new Error(`${label} can't include a web address.`);
  }
  return text;
}

/** The key the per-address budgets and the 10-alert cap are counted on:
 *  lower case, "+tag" dropped from the local part, and for Gmail the dots
 *  dropped and googlemail.com read as gmail.com. Mail always goes to the
 *  address exactly as typed. alerts-migration-003.sql applies the same rule. */
export function budgetKey(email: string): string {
  const lower = email.trim().toLowerCase();
  const at = lower.lastIndexOf("@");
  if (at < 1) return lower;
  let local = lower.slice(0, at);
  let domain = lower.slice(at + 1);
  const plus = local.indexOf("+");
  if (plus > 0) local = local.slice(0, plus);
  if (domain === "googlemail.com") domain = "gmail.com";
  if (domain === "gmail.com") local = local.replace(/\./g, "");
  return `${local}@${domain}`;
}

function textField(raw: Record<string, unknown>, keys: string[], lenient: boolean): string {
  for (const key of keys) {
    const value = raw[key];
    if (value === undefined || value === null) continue;
    if (typeof value === "string") return value;
    if (!lenient) throw new Error(`Invalid value for ${key}.`);
  }
  return "";
}

function listField(raw: Record<string, unknown>, keys: string[], lenient: boolean): string[] {
  for (const key of keys) {
    const value = raw[key];
    if (value === undefined || value === null) continue;
    if (typeof value === "string") return value.split(",").map(s => s.trim()).filter(Boolean);
    if (Array.isArray(value) && value.length <= 50 && value.every(v => typeof v === "string")) {
      return (value as string[]).flatMap(v => v.split(",")).map(s => s.trim()).filter(Boolean);
    }
    if (!lenient) throw new Error(`Invalid value for ${key}.`);
  }
  return [];
}

/** Validates and canonicalises alert filters. Strict by default: unknown keys,
 *  wrong types and control characters are errors. `lenient` is for re-reading
 *  rows saved by an earlier version, where the same problems are repaired or
 *  ignored instead. */
export function normalizeAlertFilters(raw: unknown, options: {lenient?: boolean} = {}): {filters: AlertFilters; summary: string} {
  const lenient = options.lenient === true;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new Error("Filters must be an object.");
  const input = raw as Record<string, unknown>;
  if (!lenient) {
    for (const key of Object.keys(input)) {
      if (!FILTER_KEYS.has(key)) throw new Error(`Unknown filter: ${key.slice(0, 40).replace(CONTROL_RE_G, " ")}.`);
    }
    // Both spellings of one filter: one of them would be silently ignored.
    for (const [a, b] of FILTER_ALIASES) {
      if (input[a] !== undefined && input[b] !== undefined) throw new Error("Send each filter once.");
    }
  }

  const filters: AlertFilters = {};
  const parts: string[] = [];

  const kw = cleanText(textField(input, ["keywords"], lenient), "Keywords", 200, lenient);
  if (kw) {
    if (!lenient && NOTICE_ID_RE.test(kw)) {
      throw new Error("Alerts can't track a notice ID, because each amendment gets a new one. Use the solicitation number instead.");
    }
    filters.keywords = kw;
  }

  const agency = cleanText(textField(input, ["agency"], lenient), "Agency filter", 120, lenient);
  if (agency) {
    // "Army, Navy" is either agency; real names with commas are worked out when matching.
    if (!lenient && splitAgencyList(agency).length > MAX_AGENCY_LIST * 2) {
      throw new Error(`List at most ${MAX_AGENCY_LIST} agencies, separated by commas.`);
    }
    filters.agency = agency;
  }

  const naics = [...new Set(listField(input, ["naics", "naics_codes"], lenient))];
  if (naics.length) {
    if (naics.length > 10) throw new Error("At most 10 NAICS codes per alert.");
    for (const c of naics) {
      if (!NAICS_RE.test(c)) throw new Error(`Invalid NAICS code: ${c.slice(0, 20)}`);
    }
    naics.sort();
    filters.naics_codes = naics;
  }

  const types = listField(input, ["noticeType", "notice_types"], lenient);
  if (types.length) {
    const out: string[] = [];
    for (const item of types) {
      const hit = NOTICE_TYPES.find(t => t.toLowerCase() === item.toLowerCase());
      if (!hit) throw new Error(`Invalid notice type: ${item.slice(0, 60)}`);
      if (!out.includes(hit)) out.push(hit);
    }
    out.sort();
    if (out.length) filters.notice_types = out;
  }

  const setAsides = listField(input, ["setAside", "set_aside_codes"], lenient);
  if (setAsides.length) {
    const out: string[] = [];
    for (const item of setAsides) {
      const hit = SET_ASIDE_WITH_UNSPEC.find(c => c.toLowerCase() === item.toLowerCase());
      if (!hit) throw new Error(`Invalid set-aside code: ${item.slice(0, 40)}`);
      if (!out.includes(hit)) out.push(hit);
    }
    out.sort();
    if (out.length) filters.set_aside_codes = out;
  }

  // One state or a comma list ("VA, TX"), any of them. Stored sorted, so the same states are one filter.
  const stateRaw = textField(input, ["officeState", "office_state"], lenient).trim();
  if (stateRaw) {
    const codes = [...new Set(stateRaw.split(",").map(c => c.trim().toUpperCase()).filter(Boolean))];
    const bad = codes.filter(c => !STATE_CODES.has(c));
    if (!lenient && bad.length) throw new Error("Office state must be 2-letter US state or territory codes, separated by commas (e.g. VA, TX).");
    if (!lenient && codes.length > 10) throw new Error("At most 10 office states per alert.");
    const good = codes.filter(c => STATE_CODES.has(c)).sort().slice(0, 10);
    if (good.length) filters.office_state = good.join(",");
  }

  const openRaw = input.open_only ?? input.openOnly;
  if (openRaw !== undefined && openRaw !== null) {
    if (typeof openRaw !== "boolean") {
      if (!lenient) throw new Error("open_only must be true or false.");
    } else if (openRaw) {
      filters.open_only = true;
    }
  }

  if (filters.notice_types?.length) {
    if (filters.notice_types.length === 2 && filters.notice_types.includes("Combined Synopsis/Solicitation") && filters.notice_types.includes("Solicitation")) {
      parts.push("Solicitations");
    } else if (filters.notice_types.length === 2 && filters.notice_types.includes("Justification") && filters.notice_types.includes("Justification and Approval (J&A)")) {
      parts.push("Sole-Source J&As");
    } else {
      parts.push(filters.notice_types.join(", "));
    }
  }
  if (filters.naics_codes?.length) parts.push(`NAICS ${filters.naics_codes.join(", ")}`);
  if (filters.set_aside_codes?.length) parts.push(filters.set_aside_codes.join(", "));
  if (filters.agency) parts.push(filters.agency);
  if (filters.office_state) parts.push(`Office ${filters.office_state.split(",").join(", ")}`);
  if (filters.keywords) parts.push(`"${filters.keywords}"`);

  // "Open only" narrows another filter; alone it would be every open notice.
  if (!parts.length) {
    throw new Error("Pick at least one filter (NAICS, set-aside, agency, notice type, state, or keyword) before setting an alert.");
  }
  if (filters.open_only) parts.push("open only");

  return {filters, summary: parts.join(" · ")};
}

/** The Explorer view for a saved alert. URL names are the ones sam-explorer.js reads. */
function explorerLinkForFilters(f: AlertFilters, sort?: "newest", since?: string): string {
  const sp = new URLSearchParams();
  sp.set("scope", "active");
  if (f.keywords) sp.set("q", f.keywords);
  if (f.agency) sp.set("agency", f.agency);
  if (f.naics_codes?.length) sp.set("naics", f.naics_codes.join(","));
  if (f.notice_types?.length) sp.set("type", f.notice_types.join(","));
  if (f.set_aside_codes?.length) sp.set("setaside", f.set_aside_codes.join(","));
  if (f.office_state) sp.set("state", f.office_state);
  if (f.open_only) sp.set("open", "1");
  if (since) sp.set("since", since);
  if (sort) sp.set("sort", sort);
  return `${EXPLORER_URL}?${sp.toString()}`;
}

/** What a confirmation email says about the alert: built only from validated
 *  codes, never from text a stranger typed (keywords and agency are only counted
 *  or named as present). The confirm page, seen after the person opens their
 *  own link, shows the full summary. */
export function confirmationDescription(f: AlertFilters): string {
  const parts: string[] = [];
  if (f.notice_types?.length) parts.push(f.notice_types.join(", "));
  if (f.naics_codes?.length) parts.push(`NAICS ${f.naics_codes.join(", ")}`);
  if (f.set_aside_codes?.length) {
    parts.push(f.set_aside_codes.map(c => c === "(Unspecified)" ? "No set-aside" : (SET_ASIDE_NAMES[c] ?? c)).join(", "));
  }
  if (f.office_state) parts.push(`office in ${f.office_state.split(",").join(" or ")}`);
  if (f.keywords) {
    const words = f.keywords.split(/\s+/).filter(Boolean).length;
    parts.push(`${words} keyword${words === 1 ? "" : "s"}`);
  }
  if (f.agency) parts.push("agency filter");
  if (f.open_only) parts.push("open only");
  return parts.join(" · ");
}

function buildConfirmationEmail(filters: AlertFilters, confirmUrl: string, now: Date = new Date()): {subject: string; html: string; text: string} {
  const summary = confirmationDescription(filters);
  // The Explorer link carries only the validated codes too. With a keyword or
  // agency filter it would not show the alert's own results, so it is labeled
  // as the Explorer itself.
  const textFree = Boolean(filters.keywords || filters.agency);
  const explorerUrl = explorerLinkForFilters({...filters, keywords: undefined, agency: undefined});
  const explorerLabel = textFree ? "Open SAM.gov Explorer →" : "View matching notices on SAM.gov Explorer →";
  // Fixed subject: nothing a stranger typed goes into a subject line sent to
  // an address that has not confirmed yet.
  // A time stamp, never user text, keeps each confirmation its own conversation, so Gmail
  // doesn't stack them and hide the button of every older one behind "•••".
  const stamp = new Intl.DateTimeFormat("en-US", {timeZone: "America/New_York", month: "short", day: "numeric", hour: "numeric", minute: "2-digit"}).format(now);
  const subject = `${CONFIRM_SUBJECT} · ${stamp} ET`;
  const html = `<!doctype html>
<html><body style="margin:0;padding:24px 16px;background:#fcfdfb;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#172f2a;">
  <div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #dbe4de;border-radius:10px;padding:24px;">
    <div style="font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:15px;font-weight:600;margin-bottom:14px;">1102<span style="color:#007a59;">tools</span> · SAM.gov Explorer</div>
    <h2 style="margin:0 0 10px;font-size:20px;line-height:1.25;">Confirm your daily SAM.gov alert</h2>
    <p style="margin:0 0 14px;font-size:14px;line-height:1.6;color:#526961;">Open the link below, then press Confirm alert on the page to start this free daily email alert. An email is sent only when new or updated matching notices post on SAM.gov (at most one digest per day).</p>
    <div style="background:#f1f5f1;border:1px solid #dbe4de;border-radius:6px;padding:10px 12px;font-size:13.5px;font-weight:600;margin-bottom:18px;">${esc(summary)}</div>
    <a href="${esc(confirmUrl)}" style="display:inline-block;background:#007a59;color:#ffffff;text-decoration:none;font-weight:600;font-size:14px;padding:11px 18px;border-radius:6px;">Confirm alert</a>
    <p style="margin:18px 0 0;font-size:12px;line-height:1.6;color:#526961;">Didn't request this? Ignore this email and nothing will be activated.<br><a href="${esc(explorerUrl)}" style="color:#007a59;">${explorerLabel}</a></p>
  </div>
</body></html>`;
  const text = [
    "Confirm your daily SAM.gov alert (1102tools)",
    "",
    `Filters: ${summary}`,
    "",
    `Open this link, then press Confirm alert on the page: ${confirmUrl}`,
    "",
    "An email is sent only when new or updated matching notices post on SAM.gov (at most one digest per day).",
    "If you did not request this alert, simply ignore this email.",
  ].join("\n");
  return {subject, html, text};
}

/** Set-aside names as SAM.gov Explorer shows them. */
const SET_ASIDE_NAMES: Record<string, string> = {
  SBA: "Total Small Business", SBP: "Partial Small Business", "8A": "8(a) Competitive", "8AN": "8(a) Sole Source",
  SDVOSBC: "SDVOSB Set-Aside", SDVOSBS: "SDVOSB Sole Source", WOSB: "WOSB", WOSBSS: "WOSB Sole Source",
  EDWOSB: "EDWOSB", EDWOSBSS: "EDWOSB Sole Source", HZC: "HUBZone", HZS: "HUBZone Sole Source",
  VSA: "VA VOSB Set-Aside", VSS: "VA VOSB Sole Source", ISBEE: "Indian Small Business", IEE: "Indian Economic Enterprise",
  BICiv: "Buy Indian", LAS: "Local Area Set-Aside", ESB: "Emerging Small Business", NONE: "Unrestricted",
};

/** Short all-caps words SAM.gov uses as acronyms; these stay upper case. */
const AGENCY_ACRONYMS = new Set([
  "AATD", "AFB", "AFLCMC", "AFMC", "AFRL", "AFSC", "AFTC", "ACC", "AMC", "AMIC", "ARNG", "ATF", "CBP", "CDC", "CMOP",
  "CMS", "CONS", "DCMA", "DCSO", "DEA", "DHA", "DHS", "DISA", "DITCO", "DLA", "DOD", "DOE", "DOI", "DOJ", "DOL",
  "DOT", "ENDIST", "EPA", "FAA", "FBI", "FDA", "FEMA", "FHWA", "FLT", "FPAC", "FWS", "GSA", "HECSA", "HHS", "HQ",
  "HUD", "ICE", "IHS", "IRS", "LOG", "MABO", "MICC", "MRCO", "NASA", "NAVAIR", "NAVFAC", "NAVFACSYSCOM", "NAVSEA",
  "NAVSUP", "NGA", "NHLBI", "NIAID", "NIDA", "NIH", "NIST", "NIWC", "NOAA", "NPS", "NRCS", "NSA", "NUWC", "NWR",
  "OLAO", "OPM", "PCAC", "RPSO", "SAIO", "SBA", "SOCONS", "SPOC", "SSA", "TACOM", "TSA", "TXARNG", "US", "USA",
  "USACE", "USAF", "USAG", "USAID", "USCG", "USDA", "USGS", "USMC", "USPFO", "USPS", "USSF", "USSOCOM", "VA", "VAMC",
  "VHA", "WHS", "AEDC", "AFDW", "AFMETCAL", "AFNWC", "ANAD", "ASPR", "CCAD", "EBHK", "FINCEN", "FLETC", "FSIS",
  "GWACBRANCH", "HRSA", "INSCOM", "JCAS", "LGCA", "NAWC", "NCATS", "NCCIH", "NCIS", "NHGRI", "NHTSA", "NIAAA",
  "NIBIB", "NICHD", "NIDCD", "NIDCR", "NIDDK", "NIEHS", "NIGMS", "NIMH", "NIMHD", "NINDS", "NINR", "NNSA", "OMAS",
  "ORNL", "QSCBA", "QSCBB", "QTACA", "ROMK", "RRAD", "SSPO", "USCIS", "USUHS",
]);
/** Real words of three letters or fewer seen in agency names. Any other short word is an abbreviation and stays in capitals. */
const AGENCY_SHORT_WORDS = new Set([
  "ACE", "ACT", "AID", "AIR", "ANN", "ARC", "ARE", "ART", "BAT", "BAY", "BIG", "BUS", "CAP", "DIV", "FAR", "FED",
  "FIN", "FT", "GEN", "GEO", "JOB", "LAB", "LAS", "LAW", "LEE", "LOS", "MAN", "MAY", "MID", "MT", "NET", "NEW",
  "NON", "OAK", "OFF", "PRO", "RIO", "RUN", "SAN", "SEA", "SEC", "ST", "SUB", "SUN", "TAX", "USE", "WAR", "WIN",
]);
const AGENCY_SMALL_WORDS = new Set(["of", "the", "and", "for", "on", "in", "at", "to", "an", "by"]);

/** "DEPT OF THE ARMY" -> "Department of the Army"; "INTERIOR, DEPARTMENT OF THE" -> "Department of the Interior".
 *  Names SAM.gov already writes in mixed case are left alone. Checked against every agency name in the data (Dec 2026). */
function agencyName(raw: string): string {
  let s = raw.trim().replace(/\s+/g, " ");
  if (!s || /[a-z]/.test(s)) return s;
  const flipped = /^(.+?),\s*(DEPARTMENT|DEPT) OF( THE)?$/.exec(s);
  if (flipped) s = `DEPARTMENT OF${flipped[3] ?? ""} ${flipped[1]}`;
  s = s.replace(/\bDEPT\b\.?/g, "DEPARTMENT");
  const words = s.match(/[A-Z0-9][A-Z0-9&'.]*/g) ?? [];
  const last = words[words.length - 1];
  let first = true;
  return s.replace(/[A-Z0-9][A-Z0-9&'.-]*/g, whole => {
    // Office codes stay as written: CG-SEA-C21, ACC-APG.
    if (whole.includes("-") && whole.split("-").every(part => part.length <= 4)) { first = false; return whole; }
    return whole.replace(/[A-Z0-9][A-Z0-9&'.]*/g, word => {
      const isFirst = first;
      first = false;
      const bare = word.replace(/[.']/g, "");
      const lower = word.toLowerCase();
      if (!isFirst && word !== last && AGENCY_SMALL_WORDS.has(lower)) return lower;
      if (AGENCY_SHORT_WORDS.has(bare)) return lower.charAt(0).toUpperCase() + lower.slice(1);
      if (/\d/.test(word) || AGENCY_ACRONYMS.has(bare) || !/[AEIOUY]/.test(word) || bare.length <= 3 || bare.startsWith("PZ") || /^[A-Z]2ANG$/.test(bare)) return word;
      return lower.charAt(0).toUpperCase() + lower.slice(1);
    });
  }).replace(/\(([A-Za-z0-9-]+)\)/g, (_m: string, code: string) => `(${code.toUpperCase()})`);
}

/** SAM.gov titles often start with a product/service code ("53--", "R--").
 *  It is shown in grey so the eye lands on the item; the text is unchanged. */
function titleHtml(raw: string): string {
  const s = String(raw ?? "");
  const m = /^([A-Z0-9]{1,4}--)\s*/.exec(s);
  return m ? `<span style="color:#8aa198;font-weight:500;">${esc(m[1])}</span>${esc(s.slice(m[1].length))}` : esc(s);
}

/** Department, then the sub-agency, or the office when the sub-agency only repeats the department. */
function agencyLine(n: MatchedNotice, sep: string): string {
  const dept = n.department?.trim() || "";
  const sub = n.sub_tier?.trim() || "";
  const second = sub && sub.toLowerCase() !== dept.toLowerCase() ? sub : (n.office?.trim() || "");
  return [dept, second && second.toLowerCase() !== dept.toLowerCase() ? second : ""]
    .filter(Boolean).map(agencyName).join(sep);
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
/** "2026-12-12" -> "Dec 12". The date keeps each night's digest its own Gmail conversation. */
function monthDay(iso: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  return m ? `${MONTHS[Number(m[2]) - 1]} ${Number(m[3])}` : iso;
}

function shortDate(iso: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  return m ? `${MONTHS[Number(m[2]) - 1]} ${Number(m[3])}, ${m[1]}` : iso;
}

/** What the notice is: type, set-aside and deadline. */
function noticeKind(n: MatchedNotice, now: Date): string {
  const deadline = n.response_deadline ? Date.parse(n.response_deadline) : NaN;
  const day = n.response_deadline ? shortDate(n.response_deadline) : "";
  const due = day ? (Number.isFinite(deadline) && deadline < now.getTime() ? `Closed ${day}` : `Due ${day}`) : "";
  const setAside = n.set_aside_code ? (SET_ASIDE_NAMES[n.set_aside_code] ?? n.set_aside_code) : "";
  return [n.notice_type, setAside, due].filter(Boolean).join(" · ");
}

/** Reference codes: NAICS and solicitation number. */
function noticeCodes(n: MatchedNotice): string {
  return [n.naics_code ? `NAICS ${n.naics_code}` : "", n.solicitation_number ? `#${n.solicitation_number}` : ""]
    .filter(Boolean).join(" · ");
}

function awardLine(n: MatchedNotice): string {
  const amount = typeof n.award_amount === "number" && Number.isFinite(n.award_amount) && n.award_amount > 0
    ? `$${Math.round(n.award_amount).toLocaleString("en-US")}`
    : "";
  const who = awardeeName(n.awardee);
  return who || amount ? `Award: ${[who, amount].filter(Boolean).join(" · ")}` : "";
}

/** SAM.gov's awardee field carries the winner's mailing address ("GENCO SYSTEMS INC 13800 COPPERMINE RD
 *  Herndon VA 20171-6165 USA"). Mail apps turn that into a map link, so the street, state, ZIP and country
 *  are dropped, and so is a city that follows an all-caps name: "GENERAL DYNAMICS, INC.". */
export function awardeeName(raw: string | null | undefined): string {
  const words = String(raw ?? "").trim().split(/\s+/).filter(Boolean);
  if (!words.length) return "";
  const cut = words.findIndex((w, i) => i > 0 && /^\d/.test(w));
  let kept = cut === -1 ? words : words.slice(0, cut);
  while (kept.length > 1 && /^(USA|US|U\.S\.A?\.?|[A-Z]{2})$/.test(kept[kept.length - 1])) kept = kept.slice(0, -1);
  const firstTitle = kept.findIndex((w, i) => i > 0 && /[a-z]/.test(w) && kept.slice(0, i).every(x => !/[a-z]/.test(x)));
  return (firstTitle > 0 ? kept.slice(0, firstTitle) : kept).join(" ");
}

export function buildDigestEmail(
  fileDate: string,
  sections: DigestSection[],
  manageUrl: string,
  unsubAllUrl: string,
  now: Date = new Date(),
): {subject: string; html: string; text: string} {
  const totalCount = sections.reduce((acc, s) => acc + s.total, 0);
  const plus = sections.some(s => s.capped) ? "+" : "";
  const totalLabel = `${totalCount}${plus}`;
  const noun = totalCount === 1 && !plus ? "notice" : "notices";
  const firstSummary = sections[0]?.alert.summary ?? "SAM.gov";
  const rawSubject = sections.length === 1
    ? `${totalLabel} new or updated SAM.gov ${noun}: ${firstSummary} (${monthDay(fileDate)})`
    : `${totalLabel} new or updated SAM.gov ${noun} across ${sections.length} alerts (${monthDay(fileDate)})`;
  const subject = rawSubject.length > 150 ? `${rawSubject.slice(0, 149)}…` : rawSubject;

  const sectionLabel = (sec: DigestSection) => `${sec.total}${sec.capped ? "+" : ""}`;
  const moreLabel = (sec: DigestSection) => `plus ${sec.total - sec.notices.length}${sec.capped ? "+" : ""} more`;

  const htmlSections = sections.map(sec => {
    const viewUrl = explorerLinkForFilters(sec.filters, "newest");
    const moreUrl = explorerLinkForFilters(sec.filters, "newest", sec.since);
    const items = sec.notices.map(n => {
      const agency = agencyLine(n, " · ");
      const kind = noticeKind(n, now);
      const codes = noticeCodes(n);
      const award = awardLine(n);
      const explorerNoticeUrl = `${EXPLORER_URL}?notice=${encodeURIComponent(n.notice_id)}`;
      const samUrl = `https://sam.gov/opp/${encodeURIComponent(n.notice_id)}/view`;
      return `<tr><td style="padding:10px 0;border-bottom:1px solid #eef2ef;">
        <a href="${esc(explorerNoticeUrl)}" style="color:#172f2a;font-weight:600;font-size:14px;text-decoration:none;">${titleHtml(n.title)}</a>
        ${agency ? `<div style="font-size:12.5px;color:#526961;margin-top:2px;">${esc(agency)}</div>` : ""}
        ${kind ? `<div style="font-size:12.5px;color:#172f2a;margin-top:3px;">${esc(kind)}</div>` : ""}
        ${award ? `<div style="font-size:12.5px;color:#172f2a;margin-top:2px;">${esc(award)}</div>` : ""}
        <div style="font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:11px;color:#526961;margin-top:2px;">${codes ? `${esc(codes)} · ` : ""}<a href="${esc(samUrl)}" style="color:#007a59;">SAM.gov ↗</a></div>
      </td></tr>`;
    }).join("");
    const more = sec.total > sec.notices.length
      ? `<div style="padding:10px 0 0;font-size:13px;"><a href="${esc(moreUrl)}" style="color:#007a59;font-weight:600;text-decoration:none;">${esc(moreLabel(sec))} →</a></div>`
      : "";
    return `<div style="margin:0 0 22px;">
      <div style="display:flex;justify-content:space-between;align-items:baseline;background:#f1f5f1;border:1px solid #dbe4de;border-radius:6px;padding:8px 12px;margin-bottom:6px;">
        <strong style="font-size:13px;color:#172f2a;">${esc(sec.alert.summary)} (${sectionLabel(sec)})</strong>
        <a href="${esc(viewUrl)}" style="font-size:12px;color:#007a59;text-decoration:none;margin-left:10px;">Open filter →</a>
      </div>
      <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;">${items}</table>
      ${more}
    </div>`;
  }).join("");

  const html = `<!doctype html>
<html><body style="margin:0;padding:24px 16px;background:#fcfdfb;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#172f2a;">
  <div style="max-width:620px;margin:0 auto;background:#ffffff;border:1px solid #dbe4de;border-radius:10px;padding:24px;">
    <div style="font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:14px;font-weight:600;margin-bottom:12px;">1102<span style="color:#007a59;">tools</span> · SAM.gov Daily Digest · ${esc(fileDate)}</div>
    <p style="margin:0 0 18px;font-size:13.5px;color:#526961;">${totalLabel} new or updated matching ${noun} in the latest SAM.gov refresh.</p>
    ${htmlSections}
    <div style="margin-top:20px;padding-top:14px;border-top:1px solid #dbe4de;font-size:12px;color:#526961;">
      Automated alert from <a href="${EXPLORER_URL}" style="color:#007a59;">SAM.gov Explorer</a> (no-reply address).<br>
      Always confirm deadlines and attachments on SAM.gov.<br>
      <a href="${esc(manageUrl)}" style="color:#007a59;">Manage alerts</a> · <a href="${esc(unsubAllUrl)}" style="color:#526961;">Unsubscribe from all</a>
    </div>
  </div>
</body></html>`;

  const textLines = [
    `1102tools SAM.gov Daily Digest (${fileDate}) - ${totalLabel} new or updated ${noun}`,
    "",
  ];
  for (const sec of sections) {
    textLines.push(`=== ${sec.alert.summary} (${sectionLabel(sec)}) ===`);
    for (const n of sec.notices) {
      const agency = agencyLine(n, " / ");
      const award = awardLine(n);
      textLines.push(`- ${n.title}`);
      if (agency) textLines.push(`  ${agency}`);
      const kind = noticeKind(n, now);
      if (kind) textLines.push(`  ${kind}`);
      if (award) textLines.push(`  ${award}`);
      const codes = noticeCodes(n);
      if (codes) textLines.push(`  ${codes}`);
      textLines.push(`  https://sam.gov/opp/${n.notice_id}/view`);
    }
    if (sec.total > sec.notices.length) {
      textLines.push(`${moreLabel(sec)}: ${explorerLinkForFilters(sec.filters, "newest", sec.since)}`);
    }
    textLines.push("");
  }
  textLines.push(`Manage alerts: ${manageUrl}`);
  textLines.push(`Unsubscribe: ${unsubAllUrl}`);
  return {subject, html, text: textLines.join("\n")};
}

/** Latest-version notices posted on or after sinceDate that match the saved
 *  filters, newest first, at most MATCH_FETCH_LIMIT. */
async function queryAlertMatches(db: Database, f: AlertFilters, sinceDate: string, now: Date): Promise<MatchedNotice[]> {
  let from = "opportunities o";
  const where: string[] = ["o.is_latest = 1", "o.posted_date >= ?"];
  const params: unknown[] = [sinceDate];

  if (f.keywords) {
    const kw = f.keywords.trim();
    if (NOTICE_ID_RE.test(kw)) {
      // Only rows saved before notice-ID alerts were refused reach this.
      where.push("o.notice_id = ?");
      params.push(kw.toLowerCase());
    } else if (SOL_TOKEN_RE.test(kw) && /\d/.test(kw)) {
      const match = ftsQuery(kw, EXPLORER_FTS);
      const forms = solicitationNumberForms(kw);
      if (match) {
        where.push(`o.rowid IN (SELECT rowid FROM opportunities_fts WHERE opportunities_fts MATCH ? UNION SELECT rowid FROM opportunities WHERE ${solicitationMatchSql("solicitation_number", forms.length)})`);
        params.push(match, ...forms);
      } else {
        where.push(solicitationMatchSql("o.solicitation_number", forms.length));
        params.push(...forms);
      }
    } else {
      const match = ftsQuery(kw, EXPLORER_FTS);
      if (!match) return [];
      from = "opportunities_fts JOIN opportunities o ON o.rowid = opportunities_fts.rowid";
      where.push("opportunities_fts MATCH ?");
      params.push(match);
    }
  }
  if (f.notice_types?.length) {
    where.push(`o.notice_type IN (${marks(f.notice_types.length)})`);
    params.push(...f.notice_types);
  }
  if (f.naics_codes?.length) {
    const clauses: string[] = [];
    for (const raw of f.naics_codes) {
      const c = raw.toUpperCase();
      if (c.length >= 6) {
        clauses.push("o.naics_code = ?");
        params.push(c);
      } else {
        const upper = c.slice(0, -1) + String.fromCharCode(c.charCodeAt(c.length - 1) + 1);
        clauses.push("(o.naics_code >= ? AND o.naics_code < ?)");
        params.push(c, upper);
      }
    }
    where.push(`(${clauses.join(" OR ")})`);
  }
  if (f.set_aside_codes?.length) {
    const hasUnspec = f.set_aside_codes.includes("(Unspecified)");
    const realCodes = f.set_aside_codes.filter(c => c !== "(Unspecified)");
    if (hasUnspec && realCodes.length) {
      where.push(`(o.set_aside_code IS NULL OR o.set_aside_code = '' OR o.set_aside_code IN (${marks(realCodes.length)}))`);
      params.push(...realCodes);
    } else if (hasUnspec) {
      where.push("(o.set_aside_code IS NULL OR o.set_aside_code = '')");
    } else {
      where.push(`o.set_aside_code IN (${marks(realCodes.length)})`);
      params.push(...realCodes);
    }
  }
  if (f.agency) {
    // % and _ are matched literally, so "%" can never become "match everything",
    // and patterns over D1's 50-byte LIKE cap fall back to instr(lower(...)).
    const ap = agencyListPredicate(await resolveAgencyTerms(db, f.agency), ["o.department", "o.sub_tier", "o.office"], {escapeWildcards: true});
    where.push(ap.sql);
    params.push(...ap.params);
  }
  if (f.office_state) {
    const states = f.office_state.split(",");
    where.push(states.length === 1 ? "o.office_state = ?" : `o.office_state IN (${marks(states.length)})`);
    params.push(...states);
  }
  // Alerts link to Live only, so they leave out the same notices: those on or past their
  // archive date (US Eastern), which SAM.gov has archived though that day's file lists them.
  const open = f.open_only ? openOnlyClause(f.notice_types ?? [], now) : notArchivedOnSamClause(now);
  where.push(open.sql);
  params.push(...open.params);

  const sql = `SELECT o.notice_id, o.title, o.solicitation_number, o.department, o.sub_tier, o.office,
    o.notice_type, o.naics_code, o.set_aside_code, o.posted_date, o.response_deadline, o.office_state,
    o.award_amount, o.awardee
    FROM ${from} WHERE ${where.join(" AND ")}
    ORDER BY o.posted_date DESC, o.posted_at DESC LIMIT ${MATCH_FETCH_LIMIT}`;
  const res = await db.prepare(sql).bind(...params).all<MatchedNotice>();
  return res.results;
}

async function currentFileDate(db: Database): Promise<string | null> {
  try {
    const res = await db.prepare("SELECT value FROM load_status WHERE key = 'file_date'").bind().all<{value: string}>();
    return parseFileDate(res.results[0]?.value);
  } catch {
    return null;
  }
}

async function verifyTurnstile(secretKey: string, token: string, ip: string | null): Promise<boolean> {
  try {
    const form = new URLSearchParams({secret: secretKey, response: token});
    if (ip) form.set("remoteip", ip);
    const resp = await fetch(TURNSTILE_VERIFY_URL, {method: "POST", body: form, signal: AbortSignal.timeout(5_000)});
    const out = await resp.json() as {success?: unknown};
    return out?.success === true;
  } catch {
    return false;
  }
}

/** Removes an address's alerts. When none are left, its sent-notice history
 *  and confirmation-send records go too, so nothing with the address stays.
 *  Removing one alert also clears that filter's confirmation-send records, so
 *  the same alert can be set again the same day. */
function deleteStatements(db: Database, email: string, id?: string): Statement[] {
  const none = "NOT EXISTS (SELECT 1 FROM alert_subscriptions WHERE email = ?)";
  return [
    ...(id ? [db.prepare(
      "DELETE FROM alert_confirm_sends WHERE email = ? AND filter_hash = (SELECT filter_hash FROM alert_subscriptions WHERE id = ? AND email = ?)"
    ).bind(email, id, email)] : []),
    id
      ? db.prepare("DELETE FROM alert_subscriptions WHERE id = ? AND email = ?").bind(id, email)
      : db.prepare("DELETE FROM alert_subscriptions WHERE email = ?").bind(email),
    db.prepare(`DELETE FROM alert_sent_notices WHERE email = ? AND ${none}`).bind(email, email),
    db.prepare(`DELETE FROM alert_confirm_sends WHERE email = ? AND ${none}`).bind(email, email),
  ];
}

/** Counts the confirmed alerts a removal is about to delete; pending rows are
 *  not removals. Must run before the delete, in the same batch. */
function removedStatStatement(db: Database, email: string, id?: string): Statement {
  return db.prepare(
    `INSERT INTO alert_stats (day, metric, n)
     SELECT ?, 'removed', c FROM (SELECT COUNT(*) AS c FROM alert_subscriptions WHERE email = ? AND status = 'active'${id ? " AND id = ?" : ""}) WHERE c > 0
     ${STAT_UPSERT}`
  ).bind(...(id ? [easternDay(), email, id] : [easternDay(), email]));
}

/** deleteStatements with the "removed" count in front. */
function deleteWithCount(db: Database, email: string, id?: string): Statement[] {
  return [removedStatStatement(db, email, id), ...deleteStatements(db, email, id)];
}

/** Deletes an address's alerts (or one of them) and counts the rows removed.
 *  If the batch with the count fails, the delete runs alone. */
async function removeAlerts(db: Database, email: string, id?: string): Promise<void> {
  try {
    await runBatch(db, deleteWithCount(db, email, id));
  } catch {
    console.log(JSON.stringify({event: "alert_stats_write_failed"}));
    await runBatch(db, deleteStatements(db, email, id));
  }
}

function sesLogFields(err: unknown): {status: number; code: string} {
  // Never the message: SES rejection text can include the recipient address.
  return err instanceof SesError ? {status: err.status, code: err.code} : {status: 500, code: "Error"};
}

/** The account cannot send to this recipient yet (SES sandbox). */
function sesSandbox(err: unknown): boolean {
  return err instanceof SesError && /not verified|sandbox/i.test(err.message);
}

/** The sending account itself is refused: bad or revoked keys, paused or
 *  suspended sending, sandbox. Nothing about the recipient. */
function sesAccountProblem(err: unknown): boolean {
  if (!(err instanceof SesError)) return false;
  return err.status === 401 || err.status === 403 || sesSandbox(err)
    || /AccountSuspended|SendingPaused|MailFromDomainNotVerified|AccessDenied|InvalidClientTokenId|SignatureDoesNotMatch|UnrecognizedClient/i.test(err.code);
}

const SES_EVENT_TEXT = {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"};
const SES_EVENT_MAX_BYTES = 256_000;

async function readBoundedBytes(request: Request, maxBytes: number): Promise<string | null> {
  const cl = Number(request.headers.get("Content-Length") ?? "0");
  if (Number.isFinite(cl) && cl > maxBytes) return null;
  const reader = request.body?.getReader();
  if (!reader) return "";
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > maxBytes) {
      await reader.cancel();
      return null;
    }
    chunks.push(value);
  }
  const out = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return new TextDecoder().decode(out);
}

/** An address as SES lists it, possibly "Name <a@b>", lower-cased. */
function eventAddress(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const m = /<([^<>]+)>\s*$/.exec(raw);
  const addr = (m ? m[1] : raw).trim().toLowerCase();
  return addr.length <= 254 && EMAIL_RE.test(addr) ? addr : null;
}

async function handleSesEvents(request: Request, env: AlertsEnv, alertsDb: Database, deps: AlertDeps): Promise<Response> {
  const fetcher = deps.snsFetch ?? ((url: string) => fetch(url, {signal: AbortSignal.timeout(5_000)}));
  let text: string | null;
  try {
    text = await readBoundedBytes(request, SES_EVENT_MAX_BYTES);
  } catch {
    return new Response("Bad request", {status: 400, headers: SES_EVENT_TEXT});
  }
  if (text === null) return new Response("Too large", {status: 413, headers: SES_EVENT_TEXT});
  let msg: SnsMessage;
  try {
    msg = JSON.parse(text) as SnsMessage;
    if (!msg || typeof msg !== "object" || typeof msg.Type !== "string") throw new Error("not an SNS message");
  } catch {
    return new Response("Bad request", {status: 400, headers: SES_EVENT_TEXT});
  }
  if (!env.SES_EVENTS_TOPIC_ARN || !await verifySnsMessage(msg, env.SES_EVENTS_TOPIC_ARN, fetcher)) {
    console.log(JSON.stringify({event: "ses_event_rejected", type: String(msg.Type).slice(0, 40)}));
    return new Response("Forbidden", {status: 403, headers: SES_EVENT_TEXT});
  }

  if (msg.Type === "SubscriptionConfirmation") {
    if (!isSnsUrl(msg.SubscribeURL)) return new Response("Forbidden", {status: 403, headers: SES_EVENT_TEXT});
    const res = await fetcher(msg.SubscribeURL).catch(() => null);
    console.log(JSON.stringify({event: "ses_event_subscription_confirmed", ok: Boolean(res?.ok)}));
    if (!res?.ok) return new Response("Could not confirm", {status: 502, headers: SES_EVENT_TEXT});
    return new Response("OK", {status: 200, headers: SES_EVENT_TEXT});
  }
  if (msg.Type !== "Notification") {
    console.log(JSON.stringify({event: "ses_event_ignored", type: msg.Type.slice(0, 40)}));
    return new Response("OK", {status: 200, headers: SES_EVENT_TEXT});
  }

  let event: Record<string, any>;
  try {
    event = JSON.parse(msg.Message);
    if (!event || typeof event !== "object") throw new Error("not an object");
  } catch {
    console.log(JSON.stringify({event: "ses_event_unreadable"}));
    return new Response("OK", {status: 200, headers: SES_EVENT_TEXT}); // a retry would not help
  }
  // Event publishing uses eventType; identity notifications use notificationType.
  const type = String(event.eventType ?? event.notificationType ?? "");
  let metric: "bounced" | "complained" | null = null;
  let list: unknown[] = [];
  if (type === "Bounce") {
    const bounceType = String(event.bounce?.bounceType ?? "");
    const recipients = Array.isArray(event.bounce?.bouncedRecipients) ? event.bounce.bouncedRecipients : [];
    if (bounceType !== "Permanent") {
      // A soft bounce (full mailbox, server busy): logged only.
      console.log(JSON.stringify({event: "ses_event", type, bounceType: bounceType.slice(0, 40), recipients: recipients.length}));
      return new Response("OK", {status: 200, headers: SES_EVENT_TEXT});
    }
    metric = "bounced";
    list = recipients;
  } else if (type === "Complaint") {
    metric = "complained";
    list = Array.isArray(event.complaint?.complainedRecipients) ? event.complaint.complainedRecipients : [];
  } else {
    console.log(JSON.stringify({event: "ses_event_ignored", type: type.slice(0, 40)}));
    return new Response("OK", {status: 200, headers: SES_EVENT_TEXT});
  }

  const addresses = [...new Set(list.map(r => eventAddress((r as {emailAddress?: unknown})?.emailAddress)).filter((a): a is string => Boolean(a)))].slice(0, 50);
  const at = new Date().toISOString();
  try {
    for (const address of addresses) {
      const key = budgetKey(address);
      // The same mailbox under other spellings (plus-tags, Gmail dots) goes too.
      const spellings = (await alertsDb.prepare(
        "SELECT DISTINCT email FROM alert_subscriptions WHERE budget_key = ? OR email = ?"
      ).bind(key, address).all<{email: string}>()).results.map(r => r.email);
      const emails = [...new Set([address, ...spellings])];
      await batchWithStats(alertsDb,
        () => [
          ...emails.flatMap(e => deleteStatements(alertsDb, e)),
          alertsDb.prepare("INSERT INTO alert_blocked (key, reason, at) VALUES (?, ?, ?) ON CONFLICT(key) DO NOTHING").bind(key, metric, at),
        ],
        () => [statStatement(alertsDb, metric!, 1)],
      );
    }
  } catch {
    // SNS retries a failed delivery.
    console.log(JSON.stringify({event: "ses_event_write_failed", type, recipients: addresses.length}));
    return new Response("Try again", {status: 500, headers: SES_EVENT_TEXT});
  }
  console.log(JSON.stringify({event: "ses_event", type, recipients: addresses.length}));
  return new Response("OK", {status: 200, headers: SES_EVENT_TEXT});
}

export async function handleAlertsApi(request: Request, url: URL, env: AlertsEnv, deps: AlertDeps = {}): Promise<Response> {
  if (request.method === "OPTIONS") {
    return new Response(null, {status: 204, headers: alertCorsHeaders(request)});
  }

  const alertsDb = env.ALERTS_DB;
  const secret = env.ALERTS_SIGNING_SECRET;
  if (!alertsDb || !secret) {
    return jsonResp({error: "Alerts service is not configured yet."}, request, 503);
  }

  const path = url.pathname;
  const send = deps.send ?? sendSesEmail;

  // POST /api/explorer/alerts/ses-events   Amazon SNS delivery of SES events.
  // The configuration set publishes hard bounces and complaints. Every message
  // must carry a valid SNS signature from the configured topic.
  if (path === "/api/explorer/alerts/ses-events" && request.method === "POST") {
    return handleSesEvents(request, env, alertsDb, deps);
  }

  // POST /api/explorer/alerts/subscribe
  if (path === "/api/explorer/alerts/subscribe" && request.method === "POST") {
    const creds = getSesCreds(env);
    if (!creds) return jsonResp({error: "Email delivery is not configured yet."}, request, 503);

    const contentType = (request.headers.get("Content-Type") ?? "").split(";")[0].trim().toLowerCase();
    if (contentType !== "application/json") {
      return jsonResp({error: "Send the request as application/json."}, request, 415);
    }
    if (foreignOrigin(request)) {
      return jsonResp({error: "Alerts can only be set from SAM.gov Explorer."}, request, 403);
    }

    const ip = request.headers.get("CF-Connecting-IP");
    if (env.ALERT_SUBSCRIBE_LIMITER) {
      // Approximate (per colo); the exact count follows. The address is the key only; it is never stored.
      const within = await env.ALERT_SUBSCRIBE_LIMITER.limit({key: `alert-subscribe:${ip || "unknown"}`}).catch(() => ({success: true}));
      if (!within.success) return jsonResp({error: IP_MINUTE_MESSAGE}, request, 429);
    }
    const unavailable = () => jsonResp({error: "Could not send confirmation email right now. Please try again in a minute."}, request, 503);

    // Exact per-IP limits. Cloudflare always sets CF-Connecting-IP; only
    // local tests arrive without one. The IP itself is never stored: the
    // minute count keys on a hash, and the daily send budget on a hash salted
    // with a secret that changes every Eastern day.
    const ipKey = ip ? await ipDayKey(secret, ip) : null;
    if (ip && ipKey) {
      const within = env.RATE_COUNTER
        ? await exactCount(env.RATE_COUNTER, await sha256Hex(`alerts-subscribe:${ip}`), SUBSCRIBES_PER_IP_PER_MINUTE)
        : null;
      if (within === false) return jsonResp({error: IP_MINUTE_MESSAGE}, request, 429);
      if (within === null) {
        // No exact counter: fall back to this IP's confirmation sends in the
        // last minute. A failed read refuses (fails closed).
        try {
          const recent = (await alertsDb.prepare("SELECT COUNT(*) AS n FROM alert_ip_sends WHERE ip_key = ? AND sent_at > ?")
            .bind(ipKey, new Date(Date.now() - 60_000).toISOString()).all<{n: number}>()).results[0];
          if (!recent) throw new Error("ip count read returned nothing");
          if (Number(recent.n) >= SUBSCRIBES_PER_IP_PER_MINUTE) return jsonResp({error: IP_MINUTE_MESSAGE}, request, 429);
        } catch {
          console.log(JSON.stringify({event: "alert_subscribe_ip_count_failed"}));
          return unavailable();
        }
      }
    }

    let body: unknown;
    try {
      const text = await request.text();
      if (text.length > MAX_BODY_CHARS) return jsonResp({error: "Request is too large."}, request, 400);
      body = JSON.parse(text);
    } catch {
      return jsonResp({error: "Invalid JSON payload."}, request, 400);
    }
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return jsonResp({error: "Invalid JSON payload."}, request, 400);
    }
    const input = body as {email?: unknown; filters?: unknown; turnstile_token?: unknown};

    const email = typeof input.email === "string" ? input.email.trim().toLowerCase() : "";
    if (!email || email.length > 254 || !EMAIL_RE.test(email)) {
      return jsonResp({error: "Please enter a valid email address."}, request, 400);
    }

    let filters: AlertFilters;
    let summary: string;
    try {
      ({filters, summary} = normalizeAlertFilters(input.filters ?? {}));
    } catch (err) {
      return jsonResp({error: err instanceof Error ? err.message : "Invalid filters."}, request, 400);
    }

    if (env.TURNSTILE_SECRET_KEY) {
      const token = typeof input.turnstile_token === "string" ? input.turnstile_token : "";
      if (!token || token.length > 4096 || !await verifyTurnstile(env.TURNSTILE_SECRET_KEY, token, ip)) {
        return jsonResp({error: "The verification check did not pass. Reload the page and try again."}, request, 403);
      }
    }

    const filtersJson = JSON.stringify(filters);
    const filterHash = await sha256Hex(filtersJson);
    const key = budgetKey(email);
    const now = Date.now();
    const nowIso = new Date(now).toISOString();
    const dayAgo = new Date(now - DAY_MS).toISOString();
    const pendingCutoff = new Date(now - PENDING_TTL_MS).toISOString();

    // One body for new, pending, already-active, blocked, over-cap and
    // out-of-budget requests, so the answer never says whether an address has
    // alerts. Only limits that depend on no address (the global cap and the
    // per-IP budget) get their own answer.
    const uniform = () => jsonResp({
      ok: true,
      status: "pending",
      summary,
      message: `Check ${email} for a confirmation link. If nothing arrives, an alert with these filters may already be active, or this address has reached its daily limit.`,
    }, request);
    const globalCap = () => jsonResp({error: GLOBAL_CAP_MESSAGE}, request, 429);
    const ipCap = () => jsonResp({error: IP_DAY_CAP_MESSAGE}, request, 429);
    // Rows written before budget keys existed match on the plain address.
    const keyParams = [key, email, key, email];

    // Reads every count the decision needs. A failed read throws and nothing is sent (fails closed).
    const readBudget = async () => {
      const row = (await alertsDb.prepare(
        `SELECT (SELECT COUNT(*) FROM alert_confirm_sends WHERE sent_at > ?) AS total,
                (SELECT COUNT(*) FROM alert_ip_sends WHERE ip_key = ?) AS by_ip,
                (SELECT COUNT(*) FROM alert_confirm_sends WHERE ${KEY_MATCH} AND sent_at > ?) AS by_key,
                (SELECT COUNT(*) FROM alert_confirm_sends WHERE ${KEY_MATCH} AND filter_hash = ? AND sent_at > ?) AS by_filter,
                EXISTS (SELECT 1 FROM alert_subscriptions WHERE ${KEY_MATCH} AND status = 'active') AS confirmed,
                EXISTS (SELECT 1 FROM alert_blocked WHERE key IN (?, ?)) AS blocked`
      ).bind(dayAgo, ipKey ?? "", ...keyParams, dayAgo, ...keyParams, filterHash, dayAgo, ...keyParams, key, email)
        .all<{total: number; by_ip: number; by_key: number; by_filter: number; confirmed: number; blocked: number}>()).results[0];
      if (!row) throw new Error("budget read returned nothing");
      return row;
    };
    /** Limits that answer on their own: the global cap, then the IP's day. */
    const capOf = (b: {total: number; by_ip: number; confirmed: number}): "global" | "reserve" | "ip" | null => {
      const total = Number(b.total);
      if (total >= CONFIRMS_GLOBAL_PER_DAY) return "global";
      if (ipKey && Number(b.by_ip) >= CONFIRMS_PER_IP_PER_DAY) return "ip";
      // The last part of the day's cap is kept for addresses with a confirmed alert.
      if (total >= CONFIRMS_GLOBAL_PER_DAY - CONFIRMS_GLOBAL_RESERVED) return Number(b.confirmed) > 0 ? "reserve" : "global";
      return null;
    };
    const refusedGlobal = async () => {
      console.log(JSON.stringify({event: "alert_confirm_global_cap"}));
      await recordStat(alertsDb, "refused_cap", 1);
      return globalCap();
    };

    // Inside the reserved part of the cap, every answer is the cap answer,
    // whether or not this address was served from the reserve, so the answer
    // never shows whether an address has a confirmed alert.
    let inReserve = false;
    const finish = () => inReserve ? globalCap() : uniform();

    let id: string;
    let inserted = false;
    let previousCreatedAt: string | null = null;
    const sendToken = crypto.randomUUID();
    try {
      const budget = await readBudget();
      const cap = capOf(budget);
      if (cap === "global") return await refusedGlobal();
      if (cap === "ip") return ipCap();
      inReserve = cap === "reserve";

      if (Number(budget.blocked) > 0) return finish();
      const existing = (await alertsDb.prepare(
        "SELECT id, status, created_at FROM alert_subscriptions WHERE email = ? AND filter_hash = ?"
      ).bind(email, filterHash).all<{id: string; status: string; created_at: string}>()).results[0];
      if (existing?.status === "active") return finish();
      // A pending alert whose confirmation went out (or is going out) in the
      // last 24 hours: one email per filter per day.
      if (existing?.status === "pending" && existing.created_at > dayAgo) return finish();
      // The tight limit guards addresses that have never confirmed anything
      // (possibly a stranger's). An address with a confirmed alert has shown
      // the mail is wanted, and may set up to the full cap in a day.
      const perEmail = Number(budget.confirmed) > 0 ? CONFIRMS_PER_CONFIRMED_EMAIL_PER_DAY : CONFIRMS_PER_EMAIL_PER_DAY;
      if (Number(budget.by_filter) >= CONFIRMS_PER_FILTER_PER_DAY || Number(budget.by_key) >= perEmail) return finish();

      // Every budget is checked again inside the write itself, and the send
      // is recorded in the same batch (one transaction), before SES is
      // called. Parallel requests therefore can never pass a budget.
      const budgetSql = `(SELECT COUNT(*) FROM alert_confirm_sends WHERE sent_at > ?)
            < (CASE WHEN EXISTS (SELECT 1 FROM alert_subscriptions WHERE ${KEY_MATCH} AND status = 'active') THEN ? ELSE ? END)
          AND (SELECT COUNT(*) FROM alert_confirm_sends WHERE ${KEY_MATCH} AND sent_at > ?)
            < (CASE WHEN EXISTS (SELECT 1 FROM alert_subscriptions WHERE ${KEY_MATCH} AND status = 'active') THEN ? ELSE ? END)
          AND (SELECT COUNT(*) FROM alert_confirm_sends WHERE ${KEY_MATCH} AND filter_hash = ? AND sent_at > ?) < ?
          AND (SELECT COUNT(*) FROM alert_ip_sends WHERE ip_key = ?) < ?
          AND NOT EXISTS (SELECT 1 FROM alert_blocked WHERE key IN (?, ?))`;
      const budgetParams = [
        dayAgo, ...keyParams, CONFIRMS_GLOBAL_PER_DAY, CONFIRMS_GLOBAL_PER_DAY - CONFIRMS_GLOBAL_RESERVED,
        ...keyParams, dayAgo, ...keyParams, CONFIRMS_PER_CONFIRMED_EMAIL_PER_DAY, CONFIRMS_PER_EMAIL_PER_DAY,
        ...keyParams, filterHash, dayAgo, CONFIRMS_PER_FILTER_PER_DAY,
        ipKey ?? "", ipKey ? CONFIRMS_PER_IP_PER_DAY : 1,
        key, email,
      ];

      let write: Statement;
      if (existing && existing.status === "pending" && existing.created_at > pendingCutoff) {
        // Same alert asked for again a day or more later: keep the row and
        // restart its 7 days. Matching on the old created_at lets only one of
        // several parallel requests through.
        id = existing.id;
        previousCreatedAt = existing.created_at;
        write = alertsDb.prepare(
          `UPDATE alert_subscriptions SET summary = ?, filters_json = ?, budget_key = ?, created_at = ?, send_token = ?
           WHERE id = ? AND status = 'pending' AND created_at = ? AND ${budgetSql}`
        ).bind(summary, filtersJson, key, nowIso, sendToken, id, existing.created_at, ...budgetParams);
      } else {
        if (existing) {
          // An expired pending row or one from before unsubscribes deleted rows.
          await alertsDb.prepare("DELETE FROM alert_subscriptions WHERE id = ? AND status != 'active'").bind(existing.id).all();
        }
        id = crypto.randomUUID();
        inserted = true;
        // Cap and insert in one statement: a duplicate becomes "no row" in
        // place of an error, and the 10-alert cap counts the budget key.
        write = alertsDb.prepare(
          `INSERT INTO alert_subscriptions (id, email, budget_key, filter_hash, filters_json, summary, status, created_at, send_token)
           SELECT ?, ?, ?, ?, ?, ?, 'pending', ?, ?
           WHERE (SELECT COUNT(*) FROM alert_subscriptions WHERE ${KEY_MATCH}
                  AND (status = 'active' OR (status = 'pending' AND created_at > ?))) < ${MAX_ALERTS_PER_EMAIL}
             AND ${budgetSql}
           ON CONFLICT(email, filter_hash) DO NOTHING`
        ).bind(id, email, key, filterHash, filtersJson, summary, nowIso, sendToken, ...keyParams, pendingCutoff, ...budgetParams);
      }
      const won = "EXISTS (SELECT 1 FROM alert_subscriptions WHERE id = ? AND send_token = ?)";
      const results = await runBatch(alertsDb, [
        write,
        alertsDb.prepare(`INSERT INTO alert_confirm_sends (email, budget_key, filter_hash, sent_at) SELECT ?, ?, ?, ? WHERE ${won}`)
          .bind(email, key, filterHash, nowIso, id, sendToken),
        ...(ipKey ? [alertsDb.prepare(`INSERT INTO alert_ip_sends (ip_key, sent_at) SELECT ?, ? WHERE ${won}`).bind(ipKey, nowIso, id, sendToken)] : []),
      ]);
      if (changesOf(results[0]) !== 1) {
        // Lost a race to a parallel request, or a budget filled up meanwhile.
        const again = capOf(await readBudget());
        if (again === "global") return await refusedGlobal();
        if (again === "ip") return ipCap();
        if (again === "reserve") inReserve = true;
        return finish();
      }
    } catch {
      console.log(JSON.stringify({event: "alert_subscribe_db_failed"}));
      return unavailable();
    }

    /** Takes back the row and the recorded send after SES definitely refused. */
    const undo = async () => {
      await runBatch(alertsDb, [
        alertsDb.prepare("DELETE FROM alert_confirm_sends WHERE email = ? AND filter_hash = ? AND sent_at = ?").bind(email, filterHash, nowIso),
        ...(ipKey ? [alertsDb.prepare("DELETE FROM alert_ip_sends WHERE rowid = (SELECT rowid FROM alert_ip_sends WHERE ip_key = ? AND sent_at = ? LIMIT 1)").bind(ipKey, nowIso)] : []),
        inserted
          // No mail went out, so no row is kept for an address that never saw a link.
          ? alertsDb.prepare("DELETE FROM alert_subscriptions WHERE id = ? AND status = 'pending' AND send_token = ?").bind(id, sendToken)
          // Put the clock back so a retry is not mistaken for a sent email.
          : alertsDb.prepare("UPDATE alert_subscriptions SET created_at = ? WHERE id = ? AND status = 'pending' AND send_token = ?").bind(previousCreatedAt, id, sendToken),
      ]).catch(() => console.log(JSON.stringify({event: "alert_confirm_undo_failed"})));
    };

    const confirmToken = await signToken({act: "confirm", id, exp: now + PENDING_TTL_MS}, secret);
    const confirmUrl = `${API_ORIGIN}/api/explorer/alerts/confirm?token=${encodeURIComponent(confirmToken)}`;
    const mail = buildConfirmationEmail(filters, confirmUrl);

    try {
      await send(creds, {
        from: FROM_ADDRESS,
        to: email,
        subject: mail.subject,
        html: mail.html,
        text: mail.text,
      });
    } catch (err) {
      if (sesMaybeSent(err)) {
        // No answer in time: the email may well arrive. The row and the
        // recorded send stay, so its link works and the budget is spent.
        console.log(JSON.stringify({event: "ses_confirm_unconfirmed", ...sesLogFields(err)}));
        return finish();
      }
      const sandbox = sesSandbox(err);
      console.log(JSON.stringify({event: "ses_confirm_failed", ...sesLogFields(err), sandbox}));
      await undo();
      if (sandbox) return jsonResp({error: "Email alerts aren't switched on yet. Try again soon."}, request, 503);
      return unavailable();
    }

    // "signups" counts confirmation emails SES accepted.
    await recordStat(alertsDb, "signups", 1);
    return finish();
  }

  // GET /api/explorer/alerts/confirm?token=...   shows a button, changes nothing
  // POST /api/explorer/alerts/confirm            activates a pending alert
  if (path === "/api/explorer/alerts/confirm" && (request.method === "GET" || request.method === "POST")) {
    let token = url.searchParams.get("token");
    if (!token && request.method === "POST") {
      const fd = await request.formData().catch(() => null);
      token = fd?.get("token")?.toString() ?? null;
    }
    const payload = await verifyToken<{act: string; id: string}>(token, secret, true);
    if (!payload || payload.act !== "confirm" || typeof payload.id !== "string" || !payload.id) {
      return invalidConfirmPage();
    }

    const readSub = async () => (await alertsDb.prepare(
      "SELECT id, email, filters_json, summary, status FROM alert_subscriptions WHERE id = ?"
    ).bind(payload.id).all<AlertRow>()).results[0];

    /** fresh: this request activated the alert. Only then does the page carry
     *  a manage link; a confirm link opened again later (it lives 7 days) must
     *  not hand out fresh 90-day manage access. */
    const activePage = async (sub: AlertRow, fresh: boolean) => {
      let manageButton = "";
      if (fresh) {
        const manageToken = await signToken({act: "manage", email: sub.email, exp: Date.now() + MANAGE_TTL_MS}, secret);
        const manageUrl = `${API_ORIGIN}/api/explorer/alerts/manage?token=${encodeURIComponent(manageToken)}`;
        manageButton = `<a class="btn" href="${esc(manageUrl)}">Manage alerts</a>`;
      }
      let filters: AlertFilters = {};
      try { filters = normalizeAlertFilters(JSON.parse(sub.filters_json), {lenient: true}).filters; } catch { /* link falls back to the plain Explorer */ }
      return htmlPage(
        "Alert active",
        "SAM.gov alert is active",
        `<p>SAM.gov is checked daily. An email goes to <strong>${esc(sub.email)}</strong> only when new or updated notices match:</p>
         <div class="pill">${esc(sub.summary)}</div>
         <p>${fresh
           ? "Multiple alerts on the same email are grouped into one daily digest."
           : "This alert was already confirmed. To change or remove it, use the Manage alerts link in any digest email."}</p>
         <div class="actions">
           <a class="btn btn-primary" href="${esc(explorerLinkForFilters(filters))}">View matching notices</a>
           ${manageButton}
         </div>`,
      );
    };

    if (request.method === "GET") {
      // Mail link scanners fetch links with GET, so a GET must never activate.
      const sub = await readSub();
      if (!sub) return invalidConfirmPage();
      if (sub.status === "active") return activePage(sub, false);
      if (sub.status !== "pending") return invalidConfirmPage();
      return htmlPage(
        "Confirm alert",
        "Confirm this SAM.gov alert",
        `<p>Press the button to start daily emails to <strong>${esc(sub.email)}</strong> for:</p>
         <div class="pill">${esc(sub.summary)}</div>
         <p>Nothing is active until the button is pressed.</p>
         <div class="actions">
           <form method="POST" action="/api/explorer/alerts/confirm" style="margin:0;">
             <input type="hidden" name="token" value="${esc(token)}">
             <button type="submit" class="btn btn-primary">Confirm alert</button>
           </form>
         </div>`,
      );
    }

    // The watermark is always the current file date: a new alert starts from
    // tonight, never from a date an earlier alert left behind.
    const fileDate = await currentFileDate(env.DB);
    const activated = await alertsDb.prepare(
      "UPDATE alert_subscriptions SET status = 'active', confirmed_at = ?, last_sent_file_date = ?, send_failures = 0 WHERE id = ? AND status = 'pending'"
    ).bind(new Date().toISOString(), fileDate, payload.id).all();
    const fresh = changesOf(activated) === 1;
    if (fresh) await recordStat(alertsDb, "confirmed", 1);
    const sub = await readSub();
    if (sub && (fresh || sub.status === "active")) return activePage(sub, fresh);
    return invalidConfirmPage();
  }

  // GET /api/explorer/alerts/manage?token=...
  if (path === "/api/explorer/alerts/manage" && request.method === "GET") {
    const token = url.searchParams.get("token");
    const payload = await verifyToken<{act: string; email: string}>(token, secret, true);
    if (!payload || payload.act !== "manage" || typeof payload.email !== "string" || !payload.email) {
      return htmlPage("Invalid link", "Manage link expired or invalid", `<p>Use the Manage Alerts link from a recent SAM.gov Explorer alert email.</p>${EXPLORER_BUTTON}`, 400);
    }

    const rows = (await alertsDb.prepare(
      "SELECT id, summary, status, created_at, filters_json FROM alert_subscriptions WHERE email = ? AND status IN ('active', 'pending') ORDER BY created_at DESC"
    ).bind(payload.email).all<AlertRow>()).results;

    // No exp: an unsubscribe link only ever removes, and must keep working.
    const unsubToken = await signToken({act: "unsub", email: payload.email}, secret);
    const listHtml = rows.length
      ? `<ul class="alert-list">${rows.map(r => `
          <li class="alert-item">
            <div>
              <div class="alert-sum">${esc(r.summary)}</div>
              <div class="alert-meta">${esc(r.status.toUpperCase())} · created ${esc(r.created_at.slice(0, 10))}</div>
            </div>
            <form method="POST" action="/api/explorer/alerts/delete" style="margin:0;">
              <input type="hidden" name="token" value="${esc(token)}">
              <input type="hidden" name="id" value="${esc(r.id)}">
              <button type="submit" class="btn btn-danger btn-sm">Remove</button>
            </form>
          </li>`).join("")}</ul>`
      : `<p>You have no active SAM.gov alerts for <strong>${esc(payload.email)}</strong>.</p>`;

    const unsubForm = rows.length
      ? `<form method="POST" action="/api/explorer/alerts/unsubscribe" style="margin:0;">
           <input type="hidden" name="token" value="${esc(unsubToken)}">
           <button type="submit" class="btn btn-danger">Unsubscribe from all</button>
         </form>`
      : "";

    return htmlPage(
      "Manage alerts",
      "Your SAM.gov alerts",
      `<p>Alerts for <strong>${esc(payload.email)}</strong> (up to ${MAX_ALERTS_PER_EMAIL} alerts, consolidated into one daily digest):</p>
       ${listHtml}
       <div class="actions">
         <a class="btn btn-primary" href="${EXPLORER_URL}">Add another alert</a>
         ${unsubForm}
       </div>`,
    );
  }

  // POST /api/explorer/alerts/delete
  if (path === "/api/explorer/alerts/delete" && request.method === "POST") {
    const fd = await request.formData().catch(() => null);
    const token = fd?.get("token")?.toString() ?? null;
    const id = fd?.get("id")?.toString() ?? "";
    const payload = await verifyToken<{act: string; email: string}>(token, secret, true);
    if (!payload || payload.act !== "manage" || typeof payload.email !== "string" || !payload.email || !id) {
      return htmlPage("Invalid request", "Could not remove alert", "<p>Invalid or expired link.</p>", 400);
    }
    await removeAlerts(alertsDb, payload.email, id);
    return new Response(null, {
      status: 303,
      headers: {
        "Location": `${API_ORIGIN}/api/explorer/alerts/manage?token=${encodeURIComponent(token!)}`,
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
      },
    });
  }

  // GET /api/explorer/alerts/unsubscribe?token=...   shows a button, changes nothing
  // POST /api/explorer/alerts/unsubscribe            deletes the alerts (RFC 8058 one-click
  //   posts here with the token in the query string, any body, no Origin)
  if (path === "/api/explorer/alerts/unsubscribe" && (request.method === "GET" || request.method === "POST")) {
    let token = url.searchParams.get("token");
    if (!token && request.method === "POST") {
      const fd = await request.formData().catch(() => null);
      token = fd?.get("token")?.toString() ?? null;
    }
    const payload = await verifyToken<{act: string; email: string; id?: string}>(token, secret, false);
    if (!payload || payload.act !== "unsub" || typeof payload.email !== "string" || !payload.email) {
      return htmlPage("Invalid link", "Unsubscribe link invalid", "<p>This unsubscribe link is not valid.</p>", 400);
    }
    const oneAlert = typeof payload.id === "string" && payload.id ? payload.id : undefined;

    if (request.method === "GET") {
      // Mail link scanners fetch links with GET, so a GET must never unsubscribe.
      return htmlPage(
        "Unsubscribe",
        "Unsubscribe from SAM.gov alerts",
        `<p>${oneAlert ? "Press the button to stop this SAM.gov Explorer alert for" : "Press the button to stop all SAM.gov Explorer alerts for"} <strong>${esc(payload.email)}</strong>. When no alerts are left, the address is deleted.</p>
         <div class="actions">
           <form method="POST" action="/api/explorer/alerts/unsubscribe" style="margin:0;">
             <input type="hidden" name="token" value="${esc(token)}">
             <button type="submit" class="btn btn-danger">Unsubscribe</button>
           </form>
           <a class="btn" href="${EXPLORER_URL}">Keep alerts</a>
         </div>`,
      );
    }

    await removeAlerts(alertsDb, payload.email, oneAlert);
    if (!request.headers.get("Accept")?.includes("text/html")) {
      return new Response("Unsubscribed", {status: 200, headers: {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}});
    }
    return htmlPage(
      "Unsubscribed",
      "You've been unsubscribed",
      `<p>${oneAlert
        ? `The SAM.gov Explorer alert for <strong>${esc(payload.email)}</strong> has been stopped.`
        : `All SAM.gov Explorer alerts for <strong>${esc(payload.email)}</strong> have been stopped and the address has been deleted.`}</p>
       <div class="actions"><a class="btn btn-primary" href="${EXPLORER_URL}">Back to SAM.gov Explorer</a></div>`,
    );
  }

  return jsonResp({error: "Not found."}, request, 404);
}

const RUN_SKIP = {usersEmailed: 0, alertsMatched: 0, errors: 0};

/** Sends the nightly digests for the current SAM.gov file date.
 *
 *  Runs from a cron tick every 5 minutes. A tick exits after two cheap reads
 *  when the file date is already done. Otherwise it claims a 14-minute lease,
 *  works through alerts not yet handled for this file date, and stops on a
 *  query or time budget; the next tick resumes. A file date is marked done
 *  when nothing is left, or after three passes that still hit errors (those
 *  alerts keep their older watermark and catch up the next night). */
export async function runNightlyAlerts(env: AlertsEnv, deps: AlertDeps = {}): Promise<NightlyResult> {
  const alertsDb = env.ALERTS_DB;
  const secret = env.ALERTS_SIGNING_SECRET;
  const creds = getSesCreds(env);
  if (!alertsDb || !secret || !creds) {
    return {skipped: "not_configured", ...RUN_SKIP};
  }
  const send = deps.send ?? sendSesEmail;
  const sleep = deps.sleep ?? ((ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms)));
  const maxQueries = deps.maxQueries ?? RUN_MAX_QUERIES;
  const maxMs = deps.maxMs ?? RUN_MAX_MS;
  const startedMs = Date.now();
  const runNow = new Date(startedMs);

  let queries = 0;
  const all = <T>(db: Database, sql: string, ...params: unknown[]) => {
    queries++;
    return db.prepare(sql).bind(...params).all<T>();
  };
  const batch = (statements: Statement[]) => {
    queries++;
    return runBatch(alertsDb, statements);
  };

  // Read 1: the file date and whether the loader is mid-write.
  const st = (await all<{file_date: string | null; loading_started_at: string | null}>(env.DB,
    `SELECT (SELECT value FROM load_status WHERE key = 'file_date') AS file_date,
            (SELECT value FROM load_status WHERE key = 'loading_started_at') AS loading_started_at`
  )).results[0];
  const fileDate = parseFileDate(st?.file_date);
  if (!fileDate) return {skipped: "no_file_date", ...RUN_SKIP};
  if (loadingMarkerFresh(st?.loading_started_at, runNow)) {
    return {skipped: "loader_in_progress", fileDate, ...RUN_SKIP};
  }

  // Read 2: is this file date done, or held by another run?
  const run = (await all<{completed_at: string | null; lease_until: string | null; attempts: number | null}>(alertsDb,
    "SELECT completed_at, lease_until, attempts FROM alert_runs WHERE file_date = ?", fileDate
  )).results[0];
  if (run?.completed_at) return {skipped: "already_processed", fileDate, ...RUN_SKIP};
  const nowIso = runNow.toISOString();
  if (run?.lease_until && run.lease_until >= nowIso) return {skipped: "locked", fileDate, ...RUN_SKIP};

  // Claim the lease in one statement; only the run whose UPDATE changed the row goes on.
  const leaseUntil = new Date(startedMs + RUN_LEASE_MS).toISOString();
  const claim = await batch([
    alertsDb.prepare("INSERT OR IGNORE INTO alert_runs (file_date, started_at) VALUES (?, ?)").bind(fileDate, nowIso),
    alertsDb.prepare(
      "UPDATE alert_runs SET lease_until = ? WHERE file_date = ? AND completed_at IS NULL AND (lease_until IS NULL OR lease_until < ?)"
    ).bind(leaseUntil, fileDate, nowIso),
  ]);
  if (changesOf(claim[1]) !== 1) return {skipped: "locked", fileDate, ...RUN_SKIP};

  let usersEmailed = 0;
  let alertsMatched = 0;
  let retryableErrors = 0; // worth another pass: failed queries, throttled sends, failed writes
  let permanentErrors = 0; // rejected addresses and unreadable saved filters
  let usersDone = 0;
  let budgetStopped = false;
  let earlyStopped = false;
  let consecutiveSendTrouble = 0;
  let lastSendMs = 0;
  // Earlier passes for this file date that ended with errors. On the last
  // allowed pass a subscriber is no longer held back by an alert that keeps failing.
  const lastPass = Number(run?.attempts ?? 0) + 1 >= RUN_MAX_ATTEMPTS;
  // Breaker on addresses SES refuses. A dead address among healthy ones is
  // skipped and counted toward its own removal, and never holds up anyone
  // after it. When most of a pass is refused, that is far more likely a
  // sending problem than a list of dead addresses, so failure counts are
  // held here and written only if the pass as a whole looks healthy.
  let sendsAnswered = 0;
  let sendsRejected = 0;
  let breakerTripped = false;
  const rejectedAddresses: {email: string; failures: number}[] = [];

  // One query per distinct filter and window per invocation, shared by every
  // subscriber who saved the same filter.
  const shared = new Map<string, {rows: MatchedNotice[]} | {failed: true}>();
  // Alerts with nothing new tonight: their watermarks move in grouped batches.
  let quietIds: string[] = [];
  const flushQuiet = async () => {
    if (!quietIds.length) return;
    const ids = quietIds;
    quietIds = [];
    try {
      await batch(chunk(ids, SQL_CHUNK).map(part => alertsDb.prepare(
        `UPDATE alert_subscriptions SET last_sent_file_date = ?, first_run_done = 1 WHERE id IN (${marks(part.length)})`
      ).bind(fileDate, ...part)));
    } catch {
      // Nothing was sent for these, so re-checking them on the next tick is harmless.
      retryableErrors++;
      console.log(JSON.stringify({event: "nightly_alert_watermark_failed", alerts: ids.length}));
    }
  };

  const processUser = async (email: string, alerts: AlertRow[]): Promise<void> => {
    const matched: {alert: AlertRow; filters: AlertFilters; rows: MatchedNotice[]; since: string}[] = [];
    const doneIds: string[] = []; // alerts whose watermark may move to this file date
    let oldestWatermark = fileDate;
    let erroredAlerts = 0;

    for (const alert of alerts) {
      let filters: AlertFilters;
      try {
        filters = normalizeAlertFilters(JSON.parse(alert.filters_json), {lenient: true}).filters;
      } catch {
        // Saved filters that cannot be read will not improve on a retry.
        permanentErrors++;
        doneIds.push(alert.id);
        console.log(JSON.stringify({event: "nightly_alert_bad_filters", alert: alert.id}));
        continue;
      }
      try {
        const watermark = cleanWatermark(alert.last_sent_file_date) ?? fileDate;
        if (watermark < oldestWatermark) oldestWatermark = watermark;
        // One day of overlap absorbs the UTC file date against SAM.gov's
        // Eastern posted date; the sent-notice table drops the repeats. The
        // first run after confirming skips it, so the first digest holds only
        // notices from the file that landed after signup, not a day of backlog.
        const sinceDate = alert.first_run_done ? minusDays(watermark, 1) : watermark;
        const key = `${alert.filter_hash}|${sinceDate}`;
        let entry = shared.get(key);
        if (!entry) {
          queries++;
          entry = await queryAlertMatches(env.DB, filters, sinceDate, runNow).then(rows => ({rows}), () => ({failed: true as const}));
          shared.set(key, entry);
        }
        if ("failed" in entry) throw new Error("match query failed");
        matched.push({alert, filters, rows: entry.rows, since: sinceDate});
        doneIds.push(alert.id);
      } catch {
        // This alert keeps its watermark and is tried again on the next tick.
        erroredAlerts++;
        retryableErrors++;
        console.log(JSON.stringify({event: "nightly_alert_query_failed", alert: alert.id}));
      }
    }

    // One digest per subscriber per file date. If one of their alerts could
    // not be checked, the whole subscriber waits for the next tick, so the
    // working alerts and the failed one never arrive as two emails. On the
    // last pass for this file date the digest goes without the failed alert,
    // which keeps its watermark and catches up the next night.
    if (erroredAlerts && !lastPass) return;

    const sections: DigestSection[] = [];
    const newIds: string[] = [];
    if (matched.some(m => m.rows.length)) {
      // Anything posted inside the window was sent no earlier than two days
      // before the oldest watermark, so only that slice of history is read.
      const sentRows = (await all<{notice_id: string}>(alertsDb,
        "SELECT notice_id FROM alert_sent_notices WHERE email = ? AND sent_at >= ?", email, minusDays(oldestWatermark, 2)
      )).results;
      const seen = new Set(sentRows.map(r => r.notice_id));
      for (const m of matched) {
        const fresh = m.rows.filter(n => !seen.has(n.notice_id));
        if (!fresh.length) continue;
        for (const n of fresh) {
          seen.add(n.notice_id);
          newIds.push(n.notice_id);
        }
        sections.push({
          alert: m.alert,
          filters: m.filters,
          notices: fresh.slice(0, MAX_SHOWN_PER_ALERT),
          total: fresh.length,
          capped: m.rows.length >= MATCH_FETCH_LIMIT,
          since: m.since,
        });
      }
    }

    if (!sections.length) {
      quietIds.push(...doneIds);
      if (quietIds.length >= SQL_CHUNK) await flushQuiet();
      return;
    }

    const manageToken = await signToken({act: "manage", email, exp: Date.now() + MANAGE_TTL_MS}, secret);
    const unsubToken = await signToken({act: "unsub", email}, secret);
    const manageUrl = `${API_ORIGIN}/api/explorer/alerts/manage?token=${encodeURIComponent(manageToken)}`;
    const unsubAllUrl = `${API_ORIGIN}/api/explorer/alerts/unsubscribe?token=${encodeURIComponent(unsubToken)}`;
    const digest = buildDigestEmail(fileDate, sections, manageUrl, unsubAllUrl, runNow);

    // Record first, send second. Every notice and the watermarks are written
    // in one batch (one transaction) before SES is called, and undone only
    // when SES definitely refused the message. A database failure can then
    // cost a digest, but can never cause the same digest to be sent twice.
    const sentAt = new Date().toISOString();
    const doneAlerts = alerts.filter(a => doneIds.includes(a.id));
    try {
      await batch([
        ...chunk(newIds, 30).map(part => alertsDb.prepare(
          `INSERT OR IGNORE INTO alert_sent_notices (email, notice_id, sent_at) VALUES ${part.map(() => "(?, ?, ?)").join(", ")}`
        ).bind(...part.flatMap(nid => [email, nid, sentAt]))),
        ...chunk(doneIds, SQL_CHUNK - 2).map(part => alertsDb.prepare(
          `UPDATE alert_subscriptions SET last_sent_file_date = ?, last_sent_at = ?, first_run_done = 1 WHERE id IN (${marks(part.length)})`
        ).bind(fileDate, sentAt, ...part)),
      ]);
    } catch {
      // Nothing recorded, so nothing is sent. The subscriber is tried again next tick.
      retryableErrors++;
      console.log(JSON.stringify({event: "nightly_alert_record_failed", notices: newIds.length}));
      return;
    }

    /** Takes back the record above after SES refused the message. Rows are
     *  matched on this run's own timestamp, so older history is never touched. */
    const undo = async (): Promise<void> => {
      const essential = (): Statement[] => [
        ...chunk(newIds, SQL_CHUNK - 2).map(part => alertsDb.prepare(
          `DELETE FROM alert_sent_notices WHERE email = ? AND sent_at = ? AND notice_id IN (${marks(part.length)})`
        ).bind(email, sentAt, ...part)),
        ...doneAlerts.map(a => alertsDb.prepare(
          "UPDATE alert_subscriptions SET last_sent_file_date = ?, last_sent_at = ?, first_run_done = ? WHERE id = ?"
        ).bind(a.last_sent_file_date ?? null, a.last_sent_at ?? null, a.first_run_done ?? 0, a.id)),
      ];
      for (let attempt = 1; attempt <= 3; attempt++) {
        try {
          // The count rides along on the first try only.
          await batch(attempt === 1 ? [...essential(), statStatement(alertsDb, "send_errors", 1)] : essential());
          return;
        } catch {
          if (attempt < 3) await sleep(200 * attempt);
        }
      }
      // The record stays: this subscriber misses tonight's notices, which is
      // the safe side of the trade (a miss, never a duplicate).
      console.log(JSON.stringify({event: "nightly_alert_undo_failed", notices: newIds.length}));
    };

    // About 10 sends a second at most.
    const gap = SEND_GAP_MS - (Date.now() - lastSendMs);
    if (lastSendMs && gap > 0) await sleep(gap);
    lastSendMs = Date.now();

    try {
      await send(creds, {
        from: FROM_ADDRESS,
        to: email,
        subject: digest.subject,
        html: digest.html,
        text: digest.text,
        listUnsubscribeUrl: unsubAllUrl,
      });
    } catch (err) {
      if (sesMaybeSent(err)) {
        // No answer in time. SES may have taken the message, so it counts as
        // sent: the record stands and it is not tried again.
        usersEmailed++;
        alertsMatched += sections.length;
        consecutiveSendTrouble = 0;
        console.log(JSON.stringify({event: "nightly_alert_send_unconfirmed", ...sesLogFields(err)}));
        return;
      }
      console.log(JSON.stringify({event: "nightly_alert_send_failed", ...sesLogFields(err)}));
      await undo();
      if (sesAccountProblem(err)) {
        // The account cannot send at all. Stop; no address is at fault.
        retryableErrors++;
        earlyStopped = true;
        return;
      }
      if (sesRetryable(err)) {
        // Throttled or unreachable even after the sender's own retries. The
        // subscriber is tried again on the next tick; three in a row means
        // SES is not taking mail right now, so the run stops and resumes later.
        retryableErrors++;
        consecutiveSendTrouble++;
        if (consecutiveSendTrouble >= THROTTLE_STOP_AFTER) earlyStopped = true;
        if (sesThrottled(err)) await sleep(1_000);
        return;
      }
      // SES refused this address. The failure count is held until the pass
      // ends (see the breaker above); three refused nights in a row remove
      // the address.
      permanentErrors++;
      consecutiveSendTrouble = 0;
      sendsAnswered++;
      sendsRejected++;
      rejectedAddresses.push({email, failures: Math.max(0, ...alerts.map(a => Number(a.send_failures ?? 0))) + 1});
      if (sendsAnswered >= BREAKER_STOP_SENDS && sendsRejected === sendsAnswered) {
        // Every send so far was refused. Stop the pass; a later tick tries again.
        breakerTripped = true;
        earlyStopped = true;
      }
      return;
    }

    // SES has the message, and it is already recorded.
    usersEmailed++;
    alertsMatched += sections.length;
    consecutiveSendTrouble = 0;
    sendsAnswered++;
    const shown = sections.reduce((acc, sec) => acc + sec.notices.length, 0);
    const hadFailures = alerts.some(a => Number(a.send_failures ?? 0) > 0);
    const reset = (): Statement[] => hadFailures
      ? [alertsDb.prepare("UPDATE alert_subscriptions SET send_failures = 0 WHERE email = ? AND send_failures > 0").bind(email)]
      : [];
    try {
      queries++;
      await batchWithStats(alertsDb, reset, () => [statStatement(alertsDb, "digests", 1), statStatement(alertsDb, "notices", shown)]);
    } catch {
      // Only the failure counter is affected; the next good send clears it.
      console.log(JSON.stringify({event: "nightly_alert_reset_failed"}));
    }
  };

  try {
    let cursor = "";
    let more = true;
    paging: while (more) {
      if (queries + 20 > maxQueries || Date.now() - startedMs > maxMs) {
        budgetStopped = true;
        break;
      }
      // Only alerts not yet handled for this file date, so a resumed tick
      // spends nothing on subscribers already done.
      let rows = (await all<AlertRow>(alertsDb,
        `SELECT id, email, filter_hash, filters_json, summary, status, created_at, confirmed_at, last_sent_file_date, last_sent_at, send_failures, first_run_done
         FROM alert_subscriptions
         WHERE status = 'active' AND (last_sent_file_date IS NULL OR last_sent_file_date < ?) AND email > ?
         ORDER BY email, created_at LIMIT ${RUN_PAGE_ROWS}`, fileDate, cursor
      )).results;
      if (!rows.length) break;
      more = rows.length === RUN_PAGE_ROWS;
      if (more) {
        // The last address on a full page may be cut off; leave it for the next page.
        const lastEmail = rows[rows.length - 1].email;
        const whole = rows.filter(r => r.email !== lastEmail);
        if (whole.length) rows = whole;
      }
      const byEmail = new Map<string, AlertRow[]>();
      for (const row of rows) {
        const list = byEmail.get(row.email);
        if (list) list.push(row); else byEmail.set(row.email, [row]);
      }
      for (const [email, alerts] of byEmail) {
        // Worst case for one subscriber: a query per alert, the history read,
        // the record, three tries at an undo, the count, plus the closing writes.
        if (queries + alerts.length + 10 > maxQueries || Date.now() - startedMs > maxMs) {
          budgetStopped = true;
          break paging;
        }
        cursor = email;
        try {
          await processUser(email, alerts);
          usersDone++;
        } catch {
          // One subscriber's failure never stops the subscribers after them.
          retryableErrors++;
          console.log(JSON.stringify({event: "nightly_alert_user_failed"}));
        }
        if (earlyStopped) break paging;
      }
    }
  } catch {
    retryableErrors++;
    earlyStopped = true;
    console.log(JSON.stringify({event: "nightly_alerts_page_failed"}));
  }
  await flushQuiet();

  if (breakerTripped || (sendsAnswered >= BREAKER_MIN_SENDS && sendsRejected * 2 > sendsAnswered)) {
    // Too many refusals to believe they are about the addresses. Nothing is
    // counted against anyone and nobody is removed. Those subscribers keep
    // their watermark and are tried again on a later tick or the next night.
    const stoppedEarly = breakerTripped;
    breakerTripped = true;
    console.log(JSON.stringify({event: "nightly_alerts_breaker", rejected: sendsRejected, answered: sendsAnswered, stopped: stoppedEarly}));
  } else {
    // Refusals that look like real dead addresses: count the night and move
    // the watermark so later ticks tonight do not try again; on the third
    // night in a row the address is removed.
    for (const group of chunk(rejectedAddresses, 15)) {
      const removals = group.filter(r => r.failures >= SEND_FAILURE_NIGHTS);
      const essential = (): Statement[] => group.flatMap(r => r.failures >= SEND_FAILURE_NIGHTS
        ? deleteStatements(alertsDb, r.email)
        : [alertsDb.prepare(
          "UPDATE alert_subscriptions SET send_failures = ?, last_sent_file_date = ?, first_run_done = 1 WHERE email = ? AND status = 'active'"
        ).bind(r.failures, fileDate, r.email)]);
      try {
        try {
          // The "removed" counts run first, while the rows still exist.
          await batch([...removals.map(r => removedStatStatement(alertsDb, r.email)), ...essential()]);
        } catch (err) {
          if (!removals.length) throw err;
          console.log(JSON.stringify({event: "alert_stats_write_failed"}));
          await batch(essential());
        }
        if (removals.length) console.log(JSON.stringify({event: "nightly_alert_address_removed", addresses: removals.length}));
      } catch {
        retryableErrors++;
        console.log(JSON.stringify({event: "nightly_alert_failure_count_failed", addresses: group.length}));
      }
    }
  }

  // Close out. Counters add up across resumed ticks.
  const reachedEnd = !budgetStopped && !earlyStopped;
  let complete = reachedEnd && retryableErrors === 0 && !breakerTripped;
  // A pass counts as an attempt when it could not finish for a reason other
  // than the budget: errors remain at the end, the run stopped early, or the
  // budget ran out with no subscriber handled at all.
  const attempt = !complete && (earlyStopped || reachedEnd || usersDone === 0) ? 1 : 0;
  if (!complete && attempt && Number(run?.attempts ?? 0) + attempt >= RUN_MAX_ATTEMPTS) complete = true;
  const errors = retryableErrors + permanentErrors;
  const finishedIso = new Date().toISOString();
  // The run row is only touched while it still carries this run's own lease
  // value. A run that outlived its lease neither completes the file date nor
  // clears the lease of the run that now holds it.
  const closing: Statement[] = [
    alertsDb.prepare(
      `UPDATE alert_runs SET users_emailed = users_emailed + ?, alerts_matched = alerts_matched + ?, errors = errors + ?,
         attempts = attempts + ?, lease_until = NULL, completed_at = ? WHERE file_date = ? AND lease_until = ?`
    ).bind(usersEmailed, alertsMatched, errors, attempt, complete ? finishedIso : null, fileDate, leaseUntil),
  ];
  const nowMs = Date.now();
  const expiredBefore = new Date(nowMs - PENDING_TTL_MS).toISOString();
  // Counted before the delete below, in the same batch: pending alerts nobody
  // confirmed within 7 days. They are not removals.
  const expiredStat = (): Statement => alertsDb.prepare(
    `INSERT INTO alert_stats (day, metric, n)
     SELECT ?, 'expired', c FROM (SELECT COUNT(*) AS c FROM alert_subscriptions WHERE status = 'pending' AND created_at < ?) WHERE c > 0
     ${STAT_UPSERT}`
  ).bind(easternDay(), expiredBefore);
  if (complete) {
    closing.push(
      alertsDb.prepare("DELETE FROM alert_sent_notices WHERE sent_at < ?").bind(new Date(nowMs - SENT_DEDUPE_DAYS * DAY_MS).toISOString()),
      alertsDb.prepare("DELETE FROM alert_confirm_sends WHERE sent_at < ?").bind(new Date(nowMs - CONFIRM_SENDS_KEEP_MS).toISOString()),
      alertsDb.prepare("DELETE FROM alert_ip_sends WHERE sent_at < ?").bind(new Date(nowMs - IP_SENDS_KEEP_MS).toISOString()),
      alertsDb.prepare("DELETE FROM alert_subscriptions WHERE status = 'pending' AND created_at < ?").bind(expiredBefore),
      // Rows from before unsubscribing deleted the row outright.
      alertsDb.prepare("DELETE FROM alert_subscriptions WHERE status = 'unsubscribed'").bind(),
    );
  }
  try {
    let closed: {results: unknown[]}[];
    if (complete) {
      try {
        // The count goes first, while the expired rows still exist.
        closed = (await batch([expiredStat(), ...closing])).slice(1);
      } catch {
        // A count must never stop the close-out: run it again without.
        console.log(JSON.stringify({event: "alert_stats_write_failed"}));
        closed = await batch(closing);
      }
    } else {
      closed = await batch(closing);
    }
    if (changesOf(closed[0]) !== 1) {
      console.log(JSON.stringify({event: "nightly_alerts_lease_lost", fileDate}));
      return {fileDate, usersEmailed, alertsMatched, errors, complete: false};
    }
  } catch {
    // The lease runs out by itself and the next tick picks the file date up.
    console.log(JSON.stringify({event: "nightly_alerts_close_failed", fileDate}));
    return {fileDate, usersEmailed, alertsMatched, errors, complete: false};
  }

  console.log(JSON.stringify({event: complete ? "nightly_alerts_complete" : "nightly_alerts_paused", fileDate, usersEmailed, alertsMatched, errors, queries}));
  return {fileDate, usersEmailed, alertsMatched, errors, complete};
}
