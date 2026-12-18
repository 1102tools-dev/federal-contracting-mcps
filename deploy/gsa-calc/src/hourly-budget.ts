/** Durable hosted request budget. Most CALC+ tools make at most one API call; vendor_rate_card makes up to two. */
export function toolBudgetCost(toolName: unknown): number {
  return toolName === "vendor_rate_card" ? 2 : 1;
}

/** Longest a call waits in line for room before it is refused instead. */
export const MAX_QUEUE_WAIT_MS = 30_000;

export interface BudgetResult {
  allowed: boolean;
  remaining: number;
  retryAfter: number;
  reason: "allowed" | "provider" | "hourly";
  /** How long an allowed call must wait in line before it goes (0 = at once). */
  waitMs: number;
  /** When it waits: "shared" for the shared budget, "source" for a government cooldown. */
  wall?: "shared" | "source";
}

export class HourlyBudget {
  private storage: Pick<DurableObjectStorage, "sql" | "transactionSync">;
  constructor(storage: Pick<DurableObjectStorage, "sql" | "transactionSync">) {
    this.storage = storage;
    storage.sql.exec("CREATE TABLE IF NOT EXISTS calc_hourly_attempts_v1 (id INTEGER PRIMARY KEY, started_ms INTEGER NOT NULL)");
    storage.sql.exec("CREATE TABLE IF NOT EXISTS calc_provider_cooldown_v1 (id INTEGER PRIMARY KEY CHECK (id = 1), until_ms INTEGER NOT NULL)");
  }
  observeCooldown(seconds: number, now = Date.now()) {
    const until = now + Math.ceil(seconds) * 1000;
    if (!Number.isFinite(seconds) || seconds < 0 || !Number.isSafeInteger(until)) throw new Error("Invalid provider cooldown");
    this.storage.sql.exec("INSERT INTO calc_provider_cooldown_v1 (id, until_ms) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET until_ms = MAX(until_ms, excluded.until_ms)", until);
  }
  /** Take a place in line for `count` CALC+ calls. When room opens within
   * MAX_QUEUE_WAIT_MS (budget full, or a government cooldown ending soon), the
   * call is booked at that future time, so later callers queue behind it in
   * order, and returned allowed with waitMs. Otherwise it is refused as before. */
  reserve(now = Date.now(), count = 1): BudgetResult {
    if (!Number.isSafeInteger(now) || now < 0) throw new Error("Invalid budget clock");
    if (!Number.isSafeInteger(count) || count < 1 || count > 500) throw new Error("Invalid budget count");
    return this.storage.transactionSync(() => {
      const sql = this.storage.sql;
      sql.exec("DELETE FROM calc_hourly_attempts_v1 WHERE started_ms <= ?", now - 3_600_000);
      const row = sql.exec<{count: number; latest: number | null}>("SELECT COUNT(*) AS count, MAX(started_ms) AS latest FROM calc_hourly_attempts_v1").one();
      const cooldown = sql.exec<{until_ms: number}>("SELECT COALESCE(MAX(until_ms), 0) AS until_ms FROM calc_provider_cooldown_v1").one().until_ms;
      if (cooldown - now > MAX_QUEUE_WAIT_MS) {
        return {allowed: false, remaining: Math.max(0, 500 - row.count), retryAfter: Math.ceil((cooldown-now)/1000), reason: "provider", waitMs: 0};
      }
      // Join the back of the line: never before a call already booked, nor before the cooldown ends.
      const at = Math.max(now, cooldown, row.latest ?? 0);
      const inWindow = sql.exec<{count: number}>("SELECT COUNT(*) AS count FROM calc_hourly_attempts_v1 WHERE started_ms > ?", at - 3_600_000).one().count;
      let slotAt = at;
      if (inWindow + count > 500) {
        const need = inWindow + count - 500;
        const nth = sql.exec<{started_ms: number}>("SELECT started_ms FROM calc_hourly_attempts_v1 WHERE started_ms > ? ORDER BY started_ms ASC LIMIT 1 OFFSET ?", at - 3_600_000, need - 1).one();
        slotAt = nth.started_ms + 3_600_000;
      }
      if (slotAt - now > MAX_QUEUE_WAIT_MS) {
        return {allowed: false, remaining: Math.max(0, 500 - row.count), retryAfter: Math.max(1, Math.ceil((slotAt - now) / 1000)), reason: "hourly", waitMs: 0};
      }
      for (let i = 0; i < count; i++) {
        sql.exec("INSERT INTO calc_hourly_attempts_v1 (started_ms) VALUES (?)", slotAt);
      }
      const waitMs = slotAt - now;
      return {
        allowed: true, remaining: Math.max(0, 500 - row.count - count), retryAfter: 0, reason: "allowed", waitMs,
        ...(waitMs > 0 ? {wall: slotAt === cooldown ? "source" as const : "shared" as const} : {}),
      };
    });
  }
}

/** Hold a call in line for `ms` before it goes on. Logs counts only, never who called. */
export async function waitInLine(service: string, budget: {waitMs?: number; wall?: "shared" | "source"}): Promise<void> {
  const ms = budget.waitMs ?? 0;
  if (!(ms > 0)) return;
  console.log(JSON.stringify({event: "waited_in_line", service, wall: budget.wall ?? "shared", ms}));
  await new Promise((resolve) => setTimeout(resolve, Math.min(ms, MAX_QUEUE_WAIT_MS)));
}

/** The readable answer when a tool call is turned away by the budget or a provider cooldown. */
export function budgetMessage(budget: {reason: string; retryAfter: number}): string {
  const minutes = Math.max(1, Math.ceil(budget.retryAfter / 60));
  const wait = minutes === 1 ? "about 1 minute" : `about ${minutes} minutes`;
  return budget.reason === "provider"
    ? `The government's GSA CALC+ API is limiting requests right now. This is on the government's side. Try again in ${wait}.`
    : `The hosted GSA CALC+ server has used its shared hourly budget of 500 calls. Try again in ${wait}. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted`;
}

export class BodyTimeoutError extends Error {}

/** Bound JSON inspection by size and time before counting/forwarding requests. */
export async function readBoundedBody(request: Request, timeoutMs = 10_000): Promise<Uint8Array<ArrayBuffer> | null> {
  if (!request.body) return new Uint8Array();
  const reader = request.body.getReader();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const read = async (): Promise<Uint8Array<ArrayBuffer> | null> => {
    const chunks: Uint8Array[] = [];
    let length = 0;
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      length += value.byteLength;
      if (length > 65_536) return null;
      chunks.push(value);
    }
    const bytes = new Uint8Array(length);
    let offset = 0;
    for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
    return bytes;
  };
  try {
    return await Promise.race([read(), new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new BodyTimeoutError("Request body timed out")), timeoutMs);
    })]);
  } finally {
    clearTimeout(timer);
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
