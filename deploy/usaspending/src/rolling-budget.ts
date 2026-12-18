/** Shared 5-minute rolling budget and provider Retry-After cooldown for USAspending.
 *
 * Mirrors USASpendingPacer (500 requests per 300s) in the existing SQLite-backed
 * USASpending Durable Object so Origin and Container fallback share one
 * coordinated budget and cooldown window without requiring a new DO migration.
 */

export const USASPENDING_MAX_REQUESTS = 500;
export const USASPENDING_WINDOW_MS = 300_000;
export const PROVIDER_RETRY_AFTER_HEADER = "X-1102tools-Provider-Retry-After";
export const BUDGET_RESERVE_PATH = "/__budget/reserve";
export const BUDGET_COOLDOWN_PATH = "/__budget/cooldown";
// Mirrors TURNED_AWAY_HEADER in shared/edge.ts; kept local because node --test
// cannot resolve extensionless imports. index.test.ts asserts the two match.
const TURNED_AWAY_HEADER = "X-1102tools-Turned-Away";
const WALL_HEADER = "X-1102tools-Wall";

export interface BudgetReservation {
  allowed: boolean;
  remaining: number;
  retryAfter: number;
  reason: "allowed" | "budget" | "provider";
}

/** True when the Worker var COPY_TOOLS (a comma list; empty by default) names this tool.
 * The Origin may answer these tools from its local contracts copy, which needs no
 * government call, so a government cooldown is not checked before the Origin path. */
export function isCopyTool(copyTools: unknown, tool: string | null): boolean {
  if (tool === null || typeof copyTools !== "string") return false;
  return copyTools.split(",").some((name) => name.trim() === tool);
}

/** Most tools make 1 upstream request; get_federal_account_program_activities can make up to 5. */
export function toolBudgetCost(toolName: unknown): number {
  return toolName === "get_federal_account_program_activities" ? 5 : 1;
}

export class RollingBudget {
  private storage: Pick<DurableObjectStorage, "sql" | "transactionSync">;

  constructor(storage: Pick<DurableObjectStorage, "sql" | "transactionSync">) {
    this.storage = storage;
    storage.sql.exec(
      "CREATE TABLE IF NOT EXISTS usaspending_5m_attempts_v1 (id INTEGER PRIMARY KEY, started_ms INTEGER NOT NULL)",
    );
    storage.sql.exec(
      "CREATE TABLE IF NOT EXISTS usaspending_provider_cooldown_v1 (id INTEGER PRIMARY KEY CHECK (id = 1), until_ms INTEGER NOT NULL)",
    );
  }

  observeCooldown(seconds: number, now = Date.now()): void {
    const capped = Math.min(seconds, 3600);
    const until = now + Math.ceil(capped) * 1000;
    if (!Number.isFinite(seconds) || seconds < 0 || !Number.isSafeInteger(until)) {
      throw new Error("Invalid provider cooldown");
    }
    this.storage.sql.exec(
      "INSERT INTO usaspending_provider_cooldown_v1 (id, until_ms) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET until_ms = MAX(until_ms, excluded.until_ms)",
      until,
    );
  }

  reserve(now = Date.now(), count = 1): BudgetReservation {
    if (!Number.isSafeInteger(now) || now < 0) throw new Error("Invalid budget clock");
    // count 0 checks the provider cooldown only and records nothing.
    if (!Number.isSafeInteger(count) || count < 0 || count > USASPENDING_MAX_REQUESTS) {
      throw new Error("Invalid budget count");
    }
    return this.storage.transactionSync(() => {
      const sql = this.storage.sql;
      sql.exec("DELETE FROM usaspending_5m_attempts_v1 WHERE started_ms <= ?", now - USASPENDING_WINDOW_MS);
      const row = sql.exec<{count: number; oldest: number | null}>(
        "SELECT COUNT(*) AS count, MIN(started_ms) AS oldest FROM usaspending_5m_attempts_v1",
      ).one();
      const cooldown = sql.exec<{until_ms: number}>(
        "SELECT COALESCE(MAX(until_ms), 0) AS until_ms FROM usaspending_provider_cooldown_v1",
      ).one().until_ms;
      if (cooldown > now) {
        return {
          allowed: false,
          remaining: Math.max(0, USASPENDING_MAX_REQUESTS - row.count),
          retryAfter: Math.max(1, Math.ceil((cooldown - now) / 1000)),
          reason: "provider" as const,
        };
      }
      if (count > 0 && row.count + count > USASPENDING_MAX_REQUESTS) {
        const need = row.count + count - USASPENDING_MAX_REQUESTS;
        const nth = sql.exec<{started_ms: number}>(
          "SELECT started_ms FROM usaspending_5m_attempts_v1 ORDER BY started_ms ASC LIMIT 1 OFFSET ?",
          need - 1,
        ).one();
        return {
          allowed: false,
          remaining: Math.max(0, USASPENDING_MAX_REQUESTS - row.count),
          retryAfter: Math.max(1, Math.ceil((nth.started_ms + USASPENDING_WINDOW_MS - now) / 1000)),
          reason: "budget" as const,
        };
      }
      for (let i = 0; i < count; i++) {
        sql.exec("INSERT INTO usaspending_5m_attempts_v1 (started_ms) VALUES (?)", now);
      }
      return {
        allowed: true,
        remaining: USASPENDING_MAX_REQUESTS - row.count - count,
        retryAfter: 0,
        reason: "allowed" as const,
      };
    });
  }
}

export function budgetMessage(budget: {reason: string; retryAfter: number}): string {
  const seconds = Math.max(1, Math.ceil(budget.retryAfter));
  const wait = seconds < 60
    ? (seconds === 1 ? "about 1 second" : `about ${seconds} seconds`)
    : (() => {
        const minutes = Math.ceil(seconds / 60);
        return minutes === 1 ? "about 1 minute" : `about ${minutes} minutes`;
      })();
  return budget.reason === "provider"
    ? `The government's USAspending API is limiting requests right now. This is on the government's side. Try again in ${wait}.`
    : `The hosted USAspending server has used its shared 5-minute budget of ${USASPENDING_MAX_REQUESTS} calls. Try again in ${wait}. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted`;
}

export function budgetRejectedResponse(body: ArrayBuffer | null, budget: BudgetReservation): Response {
  let id: string | number | null = null;
  if (body) {
    try {
      const parsed = JSON.parse(new TextDecoder().decode(body)) as {id?: unknown};
      if (typeof parsed?.id === "string" || (typeof parsed?.id === "number" && Number.isSafeInteger(parsed.id))) {
        id = parsed.id;
      }
    } catch {}
  }
  const headers: Record<string, string> = {
    "Retry-After": String(budget.retryAfter),
    "X-1102tools-Budget-Remaining": String(budget.remaining),
    "Cache-Control": "no-store",
  };
  // Shared-budget throttling is a protective guardrail, not a tool_error:
  // mark it turned-away like rateLimited() so it stays out of Err 2h / WATCH.
  // Provider 429 cooldowns stay unmarked so logToolCall records upstream_error.
  if (budget.reason === "budget") {
    headers[TURNED_AWAY_HEADER] = "1";
  }
  // Which limit answered, for the Capacity dashboard (mirrors WALL_HEADER in shared/edge.ts).
  headers[WALL_HEADER] = budget.reason === "budget" ? "shared" : "source";
  return Response.json(
    {
      jsonrpc: "2.0",
      id,
      result: {
        content: [{type: "text", text: budgetMessage(budget)}],
        isError: true,
      },
    },
    {headers},
  );
}
