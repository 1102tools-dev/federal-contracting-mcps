/** Durable hosted hourly budget for the shared api.data.gov Regulations.gov key (950/hr cap). */
export const HOURLY_BUDGET_CAP = 950;
/** Longest a call waits in line for room before it is refused instead. */
export const MAX_QUEUE_WAIT_MS = 30_000;

export function toolBudgetCost(toolName: unknown): number {
  if (toolName === "get_access_status") return 0;
  if (toolName === "far_case_history") return 2;
  return 1;
}

export interface BudgetResult {
  allowed: boolean;
  remaining: number;
  retryAfter: number;
  reason: "allowed" | "provider" | "hourly";
  /** How long an allowed call must wait in line before it goes (0 = at once). */
  waitMs?: number;
  /** When it waits: "shared" for the shared budget, "source" for a government cooldown. */
  wall?: "shared" | "source";
}

export class HourlyBudget {
  private storage: Pick<DurableObjectStorage, "sql" | "transactionSync">;
  private cap: number;

  constructor(storage: Pick<DurableObjectStorage, "sql" | "transactionSync">, cap = HOURLY_BUDGET_CAP) {
    this.storage = storage;
    this.cap = Math.max(1, cap);
    storage.sql.exec("CREATE TABLE IF NOT EXISTS reg_hourly_attempts_v1 (id INTEGER PRIMARY KEY, started_ms INTEGER NOT NULL)");
    storage.sql.exec("CREATE TABLE IF NOT EXISTS reg_provider_cooldown_v1 (id INTEGER PRIMARY KEY CHECK (id = 1), until_ms INTEGER NOT NULL)");
  }

  observeCooldown(seconds: number, now = Date.now()): void {
    const until = now + Math.ceil(seconds) * 1000;
    if (!Number.isFinite(seconds) || seconds < 0 || !Number.isSafeInteger(until)) {
      throw new Error("Invalid provider cooldown");
    }
    this.storage.sql.exec(
      "INSERT INTO reg_provider_cooldown_v1 (id, until_ms) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET until_ms = MAX(until_ms, excluded.until_ms)",
      until,
    );
  }

  /** Take a place in line for `count` Regulations.gov calls. When room opens
   * within MAX_QUEUE_WAIT_MS (budget full, or a government cooldown ending soon),
   * the call is booked at that future time, so later callers queue behind it in
   * order, and returned allowed with waitMs. Otherwise it is refused as before. */
  reserve(now = Date.now(), count = 1): BudgetResult {
    if (!Number.isSafeInteger(now) || now < 0) throw new Error("Invalid budget clock");
    if (!Number.isSafeInteger(count) || count < 1 || count > this.cap) throw new Error("Invalid budget count");
    return this.storage.transactionSync(() => {
      const sql = this.storage.sql;
      sql.exec("DELETE FROM reg_hourly_attempts_v1 WHERE started_ms <= ?", now - 3_600_000);
      const row = sql.exec<{count: number; latest: number | null}>(
        "SELECT COUNT(*) AS count, MAX(started_ms) AS latest FROM reg_hourly_attempts_v1",
      ).one();
      const cooldown = sql.exec<{until_ms: number}>(
        "SELECT COALESCE(MAX(until_ms), 0) AS until_ms FROM reg_provider_cooldown_v1",
      ).one().until_ms;
      const remaining = Math.max(0, this.cap - row.count);
      if (cooldown - now > MAX_QUEUE_WAIT_MS) {
        return {
          allowed: false,
          remaining,
          retryAfter: Math.max(1, Math.ceil((cooldown - now) / 1000)),
          reason: "provider" as const,
          waitMs: 0,
        };
      }
      // Join the back of the line: never before a call already booked, nor before the cooldown ends.
      const at = Math.max(now, cooldown, row.latest ?? 0);
      const inWindow = sql.exec<{count: number}>(
        "SELECT COUNT(*) AS count FROM reg_hourly_attempts_v1 WHERE started_ms > ?",
        at - 3_600_000,
      ).one().count;
      let slotAt = at;
      if (inWindow + count > this.cap) {
        const need = inWindow + count - this.cap;
        const nth = sql.exec<{started_ms: number}>(
          "SELECT started_ms FROM reg_hourly_attempts_v1 WHERE started_ms > ? ORDER BY started_ms ASC LIMIT 1 OFFSET ?",
          at - 3_600_000,
          need - 1,
        ).one();
        slotAt = nth.started_ms + 3_600_000;
      }
      if (slotAt - now > MAX_QUEUE_WAIT_MS) {
        return {
          allowed: false,
          remaining,
          retryAfter: Math.max(1, Math.ceil((slotAt - now) / 1000)),
          reason: "hourly" as const,
          waitMs: 0,
        };
      }
      for (let i = 0; i < count; i++) {
        sql.exec("INSERT INTO reg_hourly_attempts_v1 (started_ms) VALUES (?)", slotAt);
      }
      const waitMs = slotAt - now;
      return {
        allowed: true,
        remaining: Math.max(0, this.cap - row.count - count),
        retryAfter: 0,
        reason: "allowed" as const,
        waitMs,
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

/** Readable answer when a tool call is turned away by the shared hourly budget or provider cooldown. */
export function budgetMessage(budget: {reason: string; retryAfter: number}, cap = HOURLY_BUDGET_CAP): string {
  const minutes = Math.max(1, Math.ceil(budget.retryAfter / 60));
  const wait = minutes === 1 ? "about 1 minute" : `about ${minutes} minutes`;
  return budget.reason === "provider"
    ? `The government's Regulations.gov API is limiting requests right now. This is on the government's side. Try again in ${wait}.`
    : `The hosted Regulations.gov server has used its shared hourly budget of ${cap.toLocaleString("en-US")} calls. Try again in ${wait}. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted`;
}
