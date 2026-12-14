/** Durable hosted hourly budget for the shared api.data.gov Regulations.gov key (950/hr cap). */
export const HOURLY_BUDGET_CAP = 950;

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

  reserve(now = Date.now(), count = 1): BudgetResult {
    if (!Number.isSafeInteger(now) || now < 0) throw new Error("Invalid budget clock");
    if (!Number.isSafeInteger(count) || count < 1 || count > this.cap) throw new Error("Invalid budget count");
    return this.storage.transactionSync(() => {
      const sql = this.storage.sql;
      sql.exec("DELETE FROM reg_hourly_attempts_v1 WHERE started_ms <= ?", now - 3_600_000);
      const row = sql.exec<{count: number; oldest: number | null}>(
        "SELECT COUNT(*) AS count, MIN(started_ms) AS oldest FROM reg_hourly_attempts_v1",
      ).one();
      const cooldown = sql.exec<{until_ms: number}>(
        "SELECT COALESCE(MAX(until_ms), 0) AS until_ms FROM reg_provider_cooldown_v1",
      ).one().until_ms;
      if (cooldown > now) {
        return {
          allowed: false,
          remaining: Math.max(0, this.cap - row.count),
          retryAfter: Math.max(1, Math.ceil((cooldown - now) / 1000)),
          reason: "provider" as const,
        };
      }
      if (row.count + count > this.cap) {
        const need = row.count + count - this.cap;
        const nth = sql.exec<{started_ms: number}>(
          "SELECT started_ms FROM reg_hourly_attempts_v1 ORDER BY started_ms ASC LIMIT 1 OFFSET ?",
          need - 1,
        ).one();
        return {
          allowed: false,
          remaining: Math.max(0, this.cap - row.count),
          retryAfter: Math.max(1, Math.ceil((nth.started_ms + 3_600_000 - now) / 1000)),
          reason: "hourly" as const,
        };
      }
      for (let i = 0; i < count; i++) {
        sql.exec("INSERT INTO reg_hourly_attempts_v1 (started_ms) VALUES (?)", now);
      }
      return {
        allowed: true,
        remaining: this.cap - row.count - count,
        retryAfter: 0,
        reason: "allowed" as const,
      };
    });
  }
}

/** Readable answer when a tool call is turned away by the shared hourly budget or provider cooldown. */
export function budgetMessage(budget: {reason: string; retryAfter: number}, cap = HOURLY_BUDGET_CAP): string {
  const minutes = Math.max(1, Math.ceil(budget.retryAfter / 60));
  const wait = minutes === 1 ? "about 1 minute" : `about ${minutes} minutes`;
  return budget.reason === "provider"
    ? `The government's Regulations.gov API is limiting requests right now. This is on the government's side. Try again in ${wait}.`
    : `The hosted Regulations.gov server has used its shared hourly budget of ${cap.toLocaleString("en-US")} calls. Try again in ${wait}. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted`;
}
