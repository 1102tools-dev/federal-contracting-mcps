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

/** A line instead of a wall: `limit` calls a minute, the first `limit` at
 * once, then one every 60/limit seconds. A call over the limit is given a
 * time to wait for its turn; only a wait longer than `maxWaitMs` is refused.
 * Each key keeps one timestamp (when its next spare turn comes), dropped once
 * that time passes. */
export class PacedCounter {
  #due = new Map<string, number>();
  #sweptAt = 0;

  /** Milliseconds this call waits before it runs, or -1 when that is longer than `maxWaitMs`. */
  take(key: string, limit: number, maxWaitMs: number, now = Date.now()): number {
    if (now - this.#sweptAt > 60_000) {
      for (const [k, due] of this.#due) if (due <= now) this.#due.delete(k);
      this.#sweptAt = now;
    }
    const interval = 60_000 / Math.max(1, limit);
    const due = Math.max(this.#due.get(key) ?? 0, now);
    const wait = Math.max(0, due - (60_000 - interval) - now);
    if (wait > maxWaitMs) return -1;
    this.#due.set(key, due + interval);
    return Math.ceil(wait);
  }
}

/** Header on a 204 telling the caller how long to hold the call before running it. */
export const WAIT_HEADER = "X-Wait-Ms";

/** Exact per-minute tool-call tallies for one shard of callers (see edge.ts).
 * Tallies live in memory only and reset every minute; nothing is stored.
 * With `wait` (a maximum in ms), the call is put in line rather than refused. */
export class RateCounter {
  #counter = new MinuteCounter();
  #paced = new PacedCounter();

  async fetch(request: Request): Promise<Response> {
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
