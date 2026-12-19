// Live GSA Per Diem API calls with the operator's api.data.gov key, guarded
// like the package's hosted mode (server.py _get, _pacing.py): a 24-hour
// response cache, an hourly upstream budget below api.data.gov's 1,000
// requests/hour, spacing between calls, and the provider's 429 cooldown. On
// the origin server (src/origin.ts, one process) the budget, spacing and
// cooldown are kept in memory and the cache is its MemoryCache; with `db` set
// (a D1-backed Worker, now only in development and tests) they are shared
// through D1.
import PACKAGE from "../../../servers/gsa-perdiem-mcp/server.json" with {type: "json"};
import type {Database} from "./data.ts";
import {PyFloat, dumps, loads, quote, quotePlus, squash, strip, pySlice} from "./py.ts";

export const BASE_URL = "https://api.gsa.gov/travel/perdiem/v2/rates";
/** The gsa-perdiem-mcp package version (server.json, bumped with pyproject.toml). */
export const PACKAGE_VERSION: string = PACKAGE.version;
export const USER_AGENT = `gsa-perdiem-mcp/${PACKAGE_VERSION}`;
export const HOURLY_UPSTREAM_CAP = 950;
export const REGISTERED_KEY_INTERVAL = 0.6;
// The container answered 504 after 55 seconds; a call that would wait for a
// slot longer than this (plus the 15-second request timeout) gets the busy answer now.
export const MAX_SLOT_WAIT = 40;
export const REQUEST_TIMEOUT_MS = 15_000;
export const RESPONSE_CACHE_SECONDS = 86_400;

/** A tool error whose message the user sees (MCPServer ToolError). */
export class ToolError extends Error {}

/** The request cannot finish within the hosted deadline: HTTP 504, as the container answered. */
export class DeadlineExceeded extends Error {
  constructor() { super("Request deadline exceeded while waiting or processing; retry later."); }
}

export const HOSTED_KEY_MISSING =
  "GSA Per Diem service credential is not configured. This is a server-side problem with the hosted service; " +
  "ZIP, state, and M&IE lookups for bundled fiscal years still work.";

export interface CacheLike {
  match(request: Request): Promise<Response | undefined>;
  put(request: Request, response: Response): Promise<void>;
}

export interface UpstreamPacer {
  calls: Map<number, {count: number; firstAt: number}>;
  nextStart: number;
  cooldownUntil: number;
}

export function createPacer(): UpstreamPacer {
  return {calls: new Map(), nextStart: 0, cooldownUntil: 0};
}

const DEFAULT_PACER: UpstreamPacer = createPacer();

export function resetDefaultPacer(): void {
  DEFAULT_PACER.calls.clear();
  DEFAULT_PACER.nextStart = 0;
  DEFAULT_PACER.cooldownUntil = 0;
}

export interface UpstreamOptions {
  db?: Database;
  key?: string;
  cache?: CacheLike | null;
  cacheOrigin?: string;
  fetch?: typeof fetch;
  clock?: () => number;            // milliseconds
  sleep?: (ms: number) => Promise<void>;
  hourlyCap?: number;
  interval?: number;               // seconds between upstream starts; 0 disables pacing
  maxWait?: number;
  cacheSeconds?: number;
  pacer?: UpstreamPacer;
  waitUntil?: (promise: Promise<unknown>) => void;
}

// ---------- credential-safe text ----------

export function redact(text: string, key: string | null | undefined): string {
  if (!key) return text;
  let out = text;
  for (const variant of [...new Set([key, quote(key), quotePlus(key)])].sort((a, b) => b.length - a.length)) {
    out = out.split(variant).join("[REDACTED]");
  }
  return out;
}

function redactPayload(value: unknown, key: string): unknown {
  if (typeof value === "string") return redact(value, key);
  if (Array.isArray(value)) return value.map(v => redactPayload(v, key));
  if (value && typeof value === "object" && !(value instanceof PyFloat)) {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, redactPayload(v, key)]));
  }
  return value;
}

const HTML_MARK = /<(?:!doctype|html)/i;
const TITLE = /<title[^>]*>([\s\S]*?)<\/title>/i;
const H1 = /<h1[^>]*>([\s\S]*?)<\/h1>/i;

export function cleanErrorBody(text: string | null, key?: string): string {
  if (text === null) return "(empty body)";
  text = redact(text, key);
  if (!HTML_MARK.test(text)) return pySlice(text, 400);
  const pieces: string[] = [];
  const title = TITLE.exec(text);
  if (title) pieces.push(squash(title[1]));
  const h1 = H1.exec(text);
  if (h1) {
    const h1Text = squash(h1[1]);
    if (h1Text && (!pieces.length || h1Text !== pieces[0])) pieces.push(h1Text);
  }
  return pieces.length ? pieces.join(" - ") : "upstream returned HTML page";
}

const SERVICE = "GSA Per Diem";

/** "about N minutes", rounded up, never less than one minute (_pacing.minutes_text). */
export function minutesText(seconds: number): string {
  const minutes = Math.max(1, Math.ceil(seconds / 60));
  return minutes === 1 ? "about 1 minute" : `about ${minutes} minutes`;
}

/** The government's API is down, slow, or sent something unreadable (_pacing.government_unavailable_message). */
export function unavailableMessage(reason: string): string {
  return `The government's ${SERVICE} API isn't responding right now (${reason}). This is on the government's side; try again in a few minutes.`;
}

/** The government's API is limiting requests (_pacing.government_limited_message); the hosted key adds no fact. */
export function limitedMessage(retryAfterSeconds: number | null): string {
  const wait = retryAfterSeconds === null ? "Wait a few minutes before trying again." : `Try again in ${minutesText(retryAfterSeconds)}.`;
  return `The government's ${SERVICE} API is limiting requests right now. This is on the government's side. ${wait}`;
}

/** Plain user-facing text for an HTTP error. Never includes the response body. */
export function formatError(status: number): string {
  if (status === 403) {
    return "HTTP 403: the GSA Per Diem API rejected this service's credential. This is a server-side issue; " +
      "ZIP, state, and M&IE lookups for bundled fiscal years still work without it.";
  }
  if (status === 429) return limitedMessage(null);
  if (status === 404) {
    return "HTTP 404: Endpoint not found. If you passed a city with '..' or a slash, it may have been rejected " +
      "by the API router.";
  }
  if (status >= 500) return unavailableMessage(`error ${status}`);
  return `HTTP ${status}: The government's ${SERVICE} API rejected this request.`;
}

// ---------- provider rate-limit headers (_pacing.py) ----------

const WANTED: Record<string, string> = {
  "retry-after": "retry_after", "x-ratelimit-limit": "limit", "x-ratelimit-remaining": "remaining",
  "x-ratelimit-reset": "reset", "ratelimit-limit": "limit", "ratelimit-remaining": "remaining", "ratelimit-reset": "reset",
};

function safeHeaders(headers: Headers): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [name, value] of headers) {
    const target = WANTED[name.toLowerCase()];
    if (target && !(target in out)) out[target] = pySlice(String(value), 200);
  }
  return out;
}

const PY_FLOAT = /^[+-]?(?:(?:\d(?:_?\d)*)?\.?\d(?:_?\d)*(?:[eE][+-]?\d(?:_?\d)*)?|\d(?:_?\d)*\.)$/;

/** Unix seconds when a Retry-After value ends, or null. */
export function retryAfterEpoch(value: string | undefined, now: number): number | null {
  if (value === undefined || !strip(value)) return null;
  const cleaned = strip(value);
  if (PY_FLOAT.test(cleaned)) {
    const seconds = Number(cleaned.replaceAll("_", ""));
    if (Number.isFinite(seconds) && seconds >= 0) return now + seconds;
  }
  const parsed = Date.parse(cleaned);
  return Number.isNaN(parsed) ? null : Math.max(now, parsed / 1000);
}

function networkReason(error: unknown): string {
  return error instanceof Error && (error.name === "TimeoutError" || error.name === "AbortError") ? "timed out" : "could not connect";
}

// ---------- the client ----------

export class Upstream {
  private db?: Database;
  private pacer: UpstreamPacer;
  private key: string;
  private cache: CacheLike | null;
  private cacheOrigin: string;
  private fetcher: typeof fetch;
  private clock: () => number;
  private sleep: (ms: number) => Promise<void>;
  readonly hourlyCap: number;
  private interval: number;
  private maxWait: number;
  private cacheSeconds: number;
  private waitUntil?: (promise: Promise<unknown>) => void;

  constructor(options: UpstreamOptions) {
    this.db = options.db;
    this.pacer = options.pacer ?? DEFAULT_PACER;
    this.key = strip(options.key ?? "");
    this.cache = options.cache ?? null;
    this.cacheOrigin = options.cacheOrigin ?? "https://gsa-perdiem.1102tools.com";
    this.fetcher = options.fetch ?? ((input, init) => fetch(input, init));
    this.clock = options.clock ?? Date.now;
    this.sleep = options.sleep ?? (ms => new Promise(resolve => setTimeout(resolve, ms)));
    this.hourlyCap = options.hourlyCap ?? HOURLY_UPSTREAM_CAP;
    this.interval = options.interval ?? REGISTERED_KEY_INTERVAL;
    this.maxWait = options.maxWait ?? MAX_SLOT_WAIT;
    this.cacheSeconds = options.cacheSeconds ?? RESPONSE_CACHE_SECONDS;
    this.waitUntil = options.waitUntil;
  }

  get keyConfigured(): boolean {
    return Boolean(this.key);
  }

  private cacheRequest(path: string): Request | null {
    return this.cache && this.cacheSeconds > 0 ? new Request(`${this.cacheOrigin}/__gsa-api-cache/v1/${path}`) : null;
  }

  /** Reserve one call in the rolling hour (in memory; shared through D1 when db is set),
   * checking provider cooldown first so a long 429 cooldown never burns hourly quota. */
  private async reserveHourly(): Promise<void> {
    const now = this.clock() / 1000;
    const minute = Math.floor(now / 60);
    const cutoff = minute - 60;
    if (this.db) {
      const effectiveMaxWait = this.interval > 0 ? this.maxWait : 1e12;
      const results = await this.db.batch<any>([
        this.db.prepare("INSERT OR IGNORE INTO upstream_state (id, next_start, cooldown_until) VALUES (1, 0, 0)"),
        this.db.prepare("SELECT next_start, cooldown_until FROM upstream_state WHERE id = 1"),
        this.db.prepare("DELETE FROM upstream_calls WHERE minute <= ?1").bind(cutoff),
        this.db.prepare("SELECT COALESCE(SUM(calls), 0) AS total, MIN(first_at) AS oldest FROM upstream_calls"),
        this.db.prepare(
          "INSERT INTO upstream_calls (minute, calls, first_at) " +
          "SELECT ?1, 1, ?2 " +
          "WHERE (SELECT COALESCE(SUM(calls), 0) FROM upstream_calls) < ?3 " +
          "AND (SELECT cooldown_until FROM upstream_state WHERE id = 1) - ?2 <= ?4 " +
          "AND ?5 - ?2 <= ?4 " +
          "ON CONFLICT(minute) DO UPDATE SET calls = calls + 1",
        ).bind(minute, now, this.hourlyCap, effectiveMaxWait, this.pacer.cooldownUntil),
      ]);
      const stateRow = results[1]?.results[0] as {next_start?: number; cooldown_until?: number} | undefined;
      const cooldownUntil = Math.max(stateRow?.cooldown_until ?? 0, this.pacer.cooldownUntil);
      if (this.interval > 0 && cooldownUntil > now && cooldownUntil - now > this.maxWait) {
        throw new ToolError(limitedMessage(cooldownUntil - now));
      }
      const budgetRow = results[3]?.results[0] as {total?: number; oldest?: number | null} | undefined;
      const total = Number(budgetRow?.total ?? 0);
      if (total < this.hourlyCap) return;
      const oldest = typeof budgetRow?.oldest === "number" ? budgetRow.oldest : now;
      const retry = Math.max(1, Math.ceil(oldest + 3600 - now));
      throw new ToolError(`The hosted ${SERVICE} server has used its shared hourly budget of ${this.hourlyCap} calls. Try again in ${minutesText(retry)}. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted`);
    }
    if (this.interval > 0 && this.pacer.cooldownUntil > now && this.pacer.cooldownUntil - now > this.maxWait) {
      throw new ToolError(limitedMessage(this.pacer.cooldownUntil - now));
    }
    let total = 0;
    let oldest = now;
    for (const [m, bucket] of this.pacer.calls) {
      if (m <= cutoff) {
        this.pacer.calls.delete(m);
      } else {
        total += bucket.count;
        if (bucket.firstAt < oldest) oldest = bucket.firstAt;
      }
    }
    if (total < this.hourlyCap) {
      const cur = this.pacer.calls.get(minute);
      if (cur) cur.count += 1;
      else this.pacer.calls.set(minute, {count: 1, firstAt: now});
      return;
    }
    const retry = Math.max(1, Math.ceil(oldest + 3600 - now));
    throw new ToolError(`The hosted ${SERVICE} server has used its shared hourly budget of ${this.hourlyCap} calls. Try again in ${minutesText(retry)}. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted`);
  }

  /** Claim the next start slot, at least `interval` after the previous one and after any provider cooldown. */
  private async waitForSlot(): Promise<void> {
    if (this.interval <= 0) return;
    const now = this.clock() / 1000;
    let start: number;
    if (this.db) {
      const localFloor = Math.max(now, this.pacer.nextStart, this.pacer.cooldownUntil);
      const results = await this.db.batch<any>([
        this.db.prepare("INSERT OR IGNORE INTO upstream_state (id, next_start, cooldown_until) VALUES (1, 0, 0)"),
        this.db.prepare("SELECT next_start, cooldown_until FROM upstream_state WHERE id = 1"),
        this.db.prepare(
          "UPDATE upstream_state " +
          "SET next_start = MAX(next_start, cooldown_until, ?1) + ?2 " +
          "WHERE id = 1 AND MAX(next_start, cooldown_until, ?1) - ?3 <= ?4",
        ).bind(localFloor, this.interval, now, this.maxWait),
      ]);
      const row = results[1]?.results[0] as {next_start?: number; cooldown_until?: number} | undefined;
      const cooldownUntil = Math.max(row?.cooldown_until ?? 0, this.pacer.cooldownUntil);
      const nextStart = Math.max(row?.next_start ?? 0, this.pacer.nextStart);
      if (cooldownUntil > now && cooldownUntil - now > this.maxWait) {
        throw new ToolError(limitedMessage(cooldownUntil - now));
      }
      start = Math.max(nextStart, now, cooldownUntil);
      if (start - now > this.maxWait) throw new DeadlineExceeded();
      this.pacer.nextStart = start + this.interval;
      this.pacer.cooldownUntil = Math.max(this.pacer.cooldownUntil, cooldownUntil);
    } else {
      if (this.pacer.cooldownUntil > now && this.pacer.cooldownUntil - now > this.maxWait) {
        throw new ToolError(limitedMessage(this.pacer.cooldownUntil - now));
      }
      start = Math.max(this.pacer.nextStart, now, this.pacer.cooldownUntil);
      if (start - now > this.maxWait) throw new DeadlineExceeded();
      this.pacer.nextStart = start + this.interval;
    }
    const wait = start - now;
    if (wait > 0) await this.sleep(wait * 1000);
  }

  private async recordCooldown(until: number): Promise<void> {
    if (this.interval <= 0) return;
    if (until > this.pacer.cooldownUntil) this.pacer.cooldownUntil = until;
    if (this.db) {
      await this.db.prepare(
        "INSERT INTO upstream_state (id, next_start, cooldown_until) VALUES (1, 0, ?1) " +
        "ON CONFLICT(id) DO UPDATE SET cooldown_until = MAX(cooldown_until, excluded.cooldown_until)",
      ).bind(until).all();
    }
  }

  /** GET a GSA Per Diem API path (after /rates/) and return its parsed, redacted JSON. */
  async get(path: string): Promise<any> {
    const cacheKey = this.cacheRequest(path);
    if (cacheKey) {
      // The cache only saves upstream calls; if it fails, ask GSA.
      const hit = await this.cache!.match(cacheKey).then(r => r?.text(), () => undefined);
      if (hit !== undefined) {
        try {
          return loads(hit);
        } catch {
          // A damaged entry is replaced below.
        }
      }
    }
    const key = this.key;
    if (!key) throw new ToolError(HOSTED_KEY_MISSING);
    await this.reserveHourly();
    await this.waitForSlot();
    // The key travels in api.data.gov's X-Api-Key header, never in the URL.
    let response: Response;
    let text: string;
    try {
      response = await this.fetcher(`${BASE_URL}/${path}`, {
        headers: {"User-Agent": USER_AGENT, "X-Api-Key": key},
        // httpx does not follow redirects; a 3xx is reported, not chased.
        redirect: "manual",
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      });
      text = await response.text();
    } catch (error) {
      throw new ToolError(unavailableMessage(networkReason(error)));
    }
    if (response.status === 429) {
      const now = this.clock() / 1000;
      const until = retryAfterEpoch(safeHeaders(response.headers).retry_after, now);
      if (until !== null) await this.recordCooldown(until);
      throw new ToolError(limitedMessage(until === null ? null : until - now));
    }
    if (response.status >= 400) throw new ToolError(formatError(response.status));
    let payload: unknown;
    try {
      payload = loads(text);
    } catch {
      throw new ToolError(unavailableMessage("sent an unreadable response"));
    }
    payload = redactPayload(payload, key);
    // A null payload is never served from the container's cache either.
    if (cacheKey && payload !== null) {
      const put = this.cache!.put(cacheKey, new Response(dumps(payload, null, true), {
        headers: {"Content-Type": "application/json", "Cache-Control": `max-age=${this.cacheSeconds}`},
      })).catch(() => undefined);
      if (this.waitUntil) {
        this.waitUntil(put);
      } else {
        await put;
      }
    }
    return payload;
  }
}
