// No imports: this file is loaded by every Worker and by node's test runner.

/** One minute's tallies; the RateCounter Durable Object wraps this. */
export class MinuteCounter {
  #minute = -1;
  #counts = new Map<string, number>();

  /** Count one call for `key`; true while the tally is within `limit`. */
  hit(key: string, limit: number, now = Date.now()): boolean {
    const minute = Math.floor(now / 60_000);
    if (minute !== this.#minute) {
      this.#counts.clear();
      this.#minute = minute;
    }
    const count = (this.#counts.get(key) ?? 0) + 1;
    this.#counts.set(key, count);
    return count <= limit;
  }
}

/** A line instead of a wall: `limit` calls a minute, the first `burst` (all
 * `limit` by default) at once, then one every 60/limit seconds. A call over
 * the limit is given a time to wait for its turn; only a wait longer than
 * `maxWaitMs` is refused. Each key keeps one timestamp (when its next spare
 * turn comes), dropped once that time passes. */
export class PacedCounter {
  #due = new Map<string, number>();
  #sweptAt = 0;

  /** Milliseconds this call waits before it runs, or -1 when that is longer than `maxWaitMs`. */
  take(key: string, limit: number, maxWaitMs: number, now = Date.now(), burst = limit): number {
    if (now - this.#sweptAt > 60_000) {
      for (const [k, due] of this.#due) if (due <= now) this.#due.delete(k);
      this.#sweptAt = now;
    }
    const interval = 60_000 / Math.max(1, limit);
    const due = Math.max(this.#due.get(key) ?? 0, now);
    const wait = Math.max(0, due - (Math.min(Math.max(1, burst), Math.max(1, limit)) - 1) * interval - now);
    if (wait > maxWaitMs) return -1;
    this.#due.set(key, due + interval);
    return Math.ceil(wait);
  }
}

/** Header on a 204 telling the caller how long to hold the call before running it. */
export const WAIT_HEADER = "X-Wait-Ms";
/** Header on a failover refusal (429): "failover" for the pace, "source" for a government cooldown. */
export const FAILOVER_REASON_HEADER = "X-Failover-Reason";

/** What a failover turn comes to: go (after `waitMs`), or a refusal and how long until trying again makes sense. */
export type FailoverTurn = {waitMs: number} | {reason: "failover" | "source"; retryAfter: number};

/** The pace for calls sent straight to a government site while the origin
 * server is down, counted for all callers together (one key per service), and
 * the cooldown after that site pushes back (a 429 or a 403 block). Held in the
 * RateCounter object named "failover", so every Cloudflare location shares one
 * count; each isolate also keeps one as a stand-in when that object can't be
 * reached. Memory only: nothing is stored. */
export class FailoverBudget {
  #paced = new PacedCounter();
  #cooldowns = new Map<string, number>();

  /** Take a turn for `key`: `perMinute` a minute, `burst` at once, a wait of up to `maxWaitMs`. */
  take(key: string, perMinute: number, burst: number, maxWaitMs: number, now = Date.now()): FailoverTurn {
    const cooling = this.coolingFor(key, now);
    if (cooling > 0) return {reason: "source", retryAfter: cooling};
    const waitMs = this.#paced.take(key, perMinute, maxWaitMs, now, burst);
    return waitMs < 0 ? {reason: "failover", retryAfter: 60} : {waitMs};
  }

  /** Start (or lengthen) a cooldown of `seconds` for `key`. */
  cool(key: string, seconds: number, now = Date.now()): void {
    if (!Number.isFinite(seconds) || seconds <= 0) return;
    this.#cooldowns.set(key, Math.max(this.#cooldowns.get(key) ?? 0, now + seconds * 1000));
  }

  /** Whole seconds of `key`'s cooldown still to run (0 when none). */
  coolingFor(key: string, now = Date.now()): number {
    const until = this.#cooldowns.get(key) ?? 0;
    if (until <= now) {
      this.#cooldowns.delete(key);
      return 0;
    }
    return Math.ceil((until - now) / 1000);
  }
}

/** Exact per-minute tool-call tallies for one shard of callers (see edge.ts).
 * Tallies live in memory only and reset every minute; nothing is stored.
 * With `wait` (a maximum in ms), the call is put in line rather than refused. */
export class RateCounter {
  #counter = new MinuteCounter();
  #paced = new PacedCounter();
  #failover = new FailoverBudget();

  async fetch(request: Request): Promise<Response> {
    const path = new URL(request.url).pathname;
    if (path === "/failover") {
      const {key, limit, burst, wait} = await request.json() as {key?: unknown; limit?: unknown; burst?: unknown; wait?: unknown};
      if (typeof key !== "string" || typeof limit !== "number" || typeof burst !== "number" || typeof wait !== "number") {
        return new Response(null, {status: 400});
      }
      const turn = this.#failover.take(key, limit, burst, wait);
      if ("reason" in turn) {
        return new Response(null, {status: 429, headers: {"Retry-After": String(turn.retryAfter), [FAILOVER_REASON_HEADER]: turn.reason}});
      }
      return new Response(null, {status: 204, headers: turn.waitMs > 0 ? {[WAIT_HEADER]: String(turn.waitMs)} : {}});
    }
    if (path === "/failover-cooldown") {
      const {key, seconds} = await request.json() as {key?: unknown; seconds?: unknown};
      if (typeof key !== "string" || typeof seconds !== "number") return new Response(null, {status: 400});
      this.#failover.cool(key, seconds);
      return new Response(null, {status: 204});
    }
    const {key, limit, wait} = await request.json() as {key?: unknown; limit?: unknown; wait?: unknown};
    if (typeof key !== "string" || typeof limit !== "number") return new Response(null, {status: 400});
    if (typeof wait === "number" && wait > 0) {
      const ms = this.#paced.take(key, limit, wait);
      if (ms < 0) return new Response(null, {status: 429});
      return new Response(null, {status: 204, headers: ms > 0 ? {[WAIT_HEADER]: String(ms)} : {}});
    }
    return new Response(null, {status: this.#counter.hit(key, limit) ? 204 : 429});
  }
}
