/** Durable hosted request budget. Most CALC+ tools make at most one API call; vendor_rate_card makes up to two. */
export function toolBudgetCost(toolName: unknown): number {
  return toolName === "vendor_rate_card" ? 2 : 1;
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
  reserve(now = Date.now(), count = 1) {
    if (!Number.isSafeInteger(now) || now < 0) throw new Error("Invalid budget clock");
    if (!Number.isSafeInteger(count) || count < 1 || count > 500) throw new Error("Invalid budget count");
    return this.storage.transactionSync(() => {
      const sql = this.storage.sql;
      sql.exec("DELETE FROM calc_hourly_attempts_v1 WHERE started_ms <= ?", now - 3_600_000);
      const row = sql.exec<{count: number; oldest: number | null}>("SELECT COUNT(*) AS count, MIN(started_ms) AS oldest FROM calc_hourly_attempts_v1").one();
      const cooldown = sql.exec<{until_ms: number}>("SELECT COALESCE(MAX(until_ms), 0) AS until_ms FROM calc_provider_cooldown_v1").one().until_ms;
      if (cooldown > now) {
        return {allowed: false, remaining: Math.max(0, 500 - row.count), retryAfter: Math.ceil((cooldown-now)/1000), reason: "provider"};
      }
      if (row.count + count > 500) {
        const need = row.count + count - 500;
        const nth = sql.exec<{started_ms: number}>("SELECT started_ms FROM calc_hourly_attempts_v1 ORDER BY started_ms ASC LIMIT 1 OFFSET ?", need - 1).one();
        return {allowed: false, remaining: Math.max(0, 500 - row.count), retryAfter: Math.max(1, Math.ceil((nth.started_ms + 3_600_000 - now) / 1000)), reason: "hourly"};
      }
      for (let i = 0; i < count; i++) {
        sql.exec("INSERT INTO calc_hourly_attempts_v1 (started_ms) VALUES (?)", now);
      }
      return {allowed: true, remaining: 500 - row.count - count, retryAfter: 0, reason: "allowed"};
    });
  }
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
