import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { DatabaseSync } from "node:sqlite";
import test from "node:test";

import { DEFAULT_CACHE_TTL, USASPENDING_CACHE_TTL } from "../src/cache-ttl.ts";
import { publicDocs } from "../src/public-docs.ts";
import {
  PROVIDER_RETRY_AFTER_HEADER,
  RollingBudget,
  USASPENDING_MAX_REQUESTS,
  USASPENDING_WINDOW_MS,
  MAX_QUEUE_WAIT_MS,
  budgetMessage,
  budgetRejectedResponse,
  CooldownMemo,
  isCopyTool,
  toolBudgetCost,
  waitInLine,
} from "../src/rolling-budget.ts";
import { TURNED_AWAY_HEADER, withEdgeCache, type EdgeAnswerCache } from "../../shared/edge.ts";

function makeMemorySqlStorage() {
  const db = new DatabaseSync(":memory:");
  return {
    sql: {
      exec<T = Record<string, unknown>>(query: string, ...bindings: unknown[]) {
        const stmt = db.prepare(query);
        const trimmed = query.trim().toUpperCase();
        if (trimmed.startsWith("SELECT")) {
          const rows = stmt.all(...(bindings as never[])) as T[];
          return {
            one: () => rows[0],
            toArray: () => rows,
          };
        }
        stmt.run(...(bindings as never[]));
        return {
          one: () => undefined as T,
          toArray: () => [] as T[],
        };
      },
    },
    transactionSync<T>(fn: () => T): T {
      db.exec("BEGIN");
      try {
        const out = fn();
        db.exec("COMMIT");
        return out;
      } catch (err) {
        db.exec("ROLLBACK");
        throw err;
      }
    },
  } as unknown as Pick<DurableObjectStorage, "sql" | "transactionSync">;
}

function makeMemoryEdgeCache(): EdgeAnswerCache {
  const store = new Map<string, Response>();
  return {
    async match(key: Request) {
      const hit = store.get(key.url);
      return hit ? hit.clone() : undefined;
    },
    async put(key: Request, response: Response) {
      store.set(key.url, response.clone());
    },
  };
}

const toolsContractPath = resolve(import.meta.dirname, "..", "tools-contract.json");
const toolsContract: { tools?: Array<{ name: string }> } = JSON.parse(
  readFileSync(toolsContractPath, "utf8"),
);
const knownTools = new Set((toolsContract.tools ?? []).map((t) => t.name));

test("USASPENDING_CACHE_TTL aligns with 15-minute Python _data_version() window", () => {
  assert.equal(DEFAULT_CACHE_TTL, 900);
  assert.equal(USASPENDING_CACHE_TTL.awards_last_updated, 300);
  assert.equal(USASPENDING_CACHE_TTL.get_agency_overview, 900);
  assert.equal(USASPENDING_CACHE_TTL.get_agency_awards, 900);

  for (const [tool, ttl] of Object.entries(USASPENDING_CACHE_TTL)) {
    assert.ok(
      ttl > 0 && ttl <= 900,
      `Expected ${tool} TTL (${ttl}s) to be within 1..900s to avoid post-reload staleness`,
    );
    if (knownTools.size > 0) {
      assert.ok(knownTools.has(tool), `Cache TTL entry ${tool} is not in tools-contract.json`);
    }
  }
});

test("publicDocs privacy notice reflects 15-minute edge cache TTL", () => {
  const privacy = publicDocs["/privacy"];
  assert.ok(privacy && privacy.includes("15 minutes"), "Expected /privacy to document 15-minute edge cache");
  assert.ok(privacy.includes("5 minutes"), "Expected /privacy to document 5-minute freshness cache");
  assert.ok(!privacy.includes("12 hours"), "Stale 12-hour TTL text still present in /privacy");
  assert.ok(!privacy.includes("2 hours"), "Stale 2-hour TTL text still present in /privacy");
  assert.ok(publicDocs["/support"]?.includes("1102tools"));
  assert.ok(publicDocs["/terms"]?.includes("USAspending"));
  assert.ok(publicDocs["/.well-known/openai-apps-challenge"]);
});

test("index.ts wires DEFAULT_CACHE_TTL, USASPENDING_CACHE_TTL, request, and shared budget DO", () => {
  const indexSource = readFileSync(resolve(import.meta.dirname, "..", "src", "index.ts"), "utf8");
  assert.ok(indexSource.includes("ttl: USASPENDING_CACHE_TTL"));
  assert.ok(indexSource.includes("defaultTtl: DEFAULT_CACHE_TTL"));
  assert.ok(!indexSource.includes("defaultTtl: 7200"));
  // USA-1: request passed into withEdgeCache
  assert.match(indexSource, /withEdgeCache\([\s\S]*?\brequest\b[\s\S]*?\)/);
  // USA-7: shared budget & cooldown coordinated around originFirst and header stripped
  assert.ok(indexSource.includes("BUDGET_RESERVE_PATH"));
  assert.ok(indexSource.includes("BUDGET_COOLDOWN_PATH"));
  assert.ok(indexSource.includes("PROVIDER_RETRY_AFTER_HEADER"));
});

test("USA-1: withEdgeCache isolates 2026-07-28 vs handshake protocol variants and honors Accept", async () => {
  const cache = makeMemoryEdgeCache();
  const payload = JSON.stringify({
    jsonrpc: "2.0",
    id: 1,
    method: "tools/call",
    params: { name: "awards_last_updated", arguments: {} },
  });
  const body = new TextEncoder().encode(payload).buffer;
  let originCalls = 0;
  const fetchOrigin = async () => {
    originCalls += 1;
    return Response.json({
      jsonrpc: "2.0",
      id: 1,
      result: { content: [{ type: "text", text: JSON.stringify({ call: originCalls }) }] },
    });
  };

  // Legacy handshake request populates handshake cache bucket
  const legacyReq = new Request("https://usaspending.1102tools.com/mcp", {
    method: "POST",
    headers: { Accept: "application/json", "MCP-Protocol-Version": "2025-11-25" },
  });
  const r1 = await withEdgeCache(body, { service: "usaspending", ttl: 300, cache, request: legacyReq }, fetchOrigin);
  assert.equal(r1.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(originCalls, 1);

  // 2026-07-28 request must NOT get the handshake cache entry
  const v2026Req = new Request("https://usaspending.1102tools.com/mcp", {
    method: "POST",
    headers: {
      Accept: "application/json",
      "MCP-Protocol-Version": "2026-07-28",
      "mcp-method": "tools/call",
      "mcp-name": "awards_last_updated",
    },
  });
  const r2 = await withEdgeCache(body, { service: "usaspending", ttl: 300, cache, request: v2026Req }, fetchOrigin);
  assert.equal(r2.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(originCalls, 2);

  // Accept: text/event-stream (no application/json) bypasses edge cache
  const sseReq = new Request("https://usaspending.1102tools.com/mcp", {
    method: "POST",
    headers: { Accept: "text/event-stream", "MCP-Protocol-Version": "2025-11-25" },
  });
  await withEdgeCache(body, { service: "usaspending", ttl: 300, cache, request: sseReq }, fetchOrigin);
  assert.equal(originCalls, 3);
});

test("USA-7: RollingBudget enforces 500/5-min window and provider Retry-After cooldown", () => {
  const budget = new RollingBudget(makeMemorySqlStorage());
  const t0 = 1_700_000_000_000;

  assert.equal(toolBudgetCost("awards_last_updated"), 1);
  assert.equal(toolBudgetCost("get_federal_account_program_activities"), 5);

  // Reserve 499, then 1 -> fills 500
  const first = budget.reserve(t0, 499);
  assert.equal(first.allowed, true);
  assert.equal(first.remaining, 1);

  const second = budget.reserve(t0 + 1000, 1);
  assert.equal(second.allowed, true);
  assert.equal(second.remaining, 0);

  // 501st within 5-minute window is rejected with budget reason
  const third = budget.reserve(t0 + 2000, 1);
  assert.equal(third.allowed, false);
  assert.equal(third.reason, "budget");
  assert.equal(third.remaining, 0);
  assert.ok(third.retryAfter >= 298 && third.retryAfter <= 300);

  // After 5-minute window expires, slots recover
  const afterWindow = budget.reserve(t0 + USASPENDING_WINDOW_MS + 1, 1);
  assert.equal(afterWindow.allowed, true);
  assert.equal(afterWindow.remaining, USASPENDING_MAX_REQUESTS - 2);

  // A long provider cooldown refuses and monotonically extends
  budget.observeCooldown(60, t0 + USASPENDING_WINDOW_MS + 1000);
  budget.observeCooldown(10, t0 + USASPENDING_WINDOW_MS + 1000); // shorter must not shrink cooldown
  const duringCooldown = budget.reserve(t0 + USASPENDING_WINDOW_MS + 15_000, 1);
  assert.equal(duringCooldown.allowed, false);
  assert.equal(duringCooldown.reason, "provider");
  assert.equal(duringCooldown.retryAfter, 46);

  // Within 30 s of the cooldown's end, the call waits in line instead
  const nearEnd = budget.reserve(t0 + USASPENDING_WINDOW_MS + 41_000, 1);
  assert.equal(nearEnd.allowed, true);
  assert.equal(nearEnd.waitMs, 20_000);
  assert.equal(nearEnd.wall, "source");

  // After cooldown expires, requests resume at once
  const afterCooldown = budget.reserve(t0 + USASPENDING_WINDOW_MS + 62_000, 1);
  assert.equal(afterCooldown.allowed, true);
  assert.equal(afterCooldown.waitMs, 0);
});

test("Wait in line: a full budget queues callers in order when room opens within 30 s, refuses when it does not", () => {
  assert.equal(MAX_QUEUE_WAIT_MS, 30_000);
  const budget = new RollingBudget(makeMemorySqlStorage());
  const t0 = 1_700_000_000_000;
  // 498 calls at t0, then 1 each at t0+10s and t0+20s: the budget is full.
  assert.equal(budget.reserve(t0, 498).allowed, true);
  assert.equal(budget.reserve(t0 + 10_000, 1).allowed, true);
  assert.equal(budget.reserve(t0 + 20_000, 1).remaining, 0);
  // At t0+5m-20s, the t0 calls age out 20 s from now: wait 20 s.
  const now = t0 + USASPENDING_WINDOW_MS - 20_000;
  const first = budget.reserve(now, 1);
  assert.deepEqual([first.allowed, first.waitMs, first.wall, first.reason], [true, 20_000, "shared", "allowed"]);
  // A second caller at the same moment queues behind the first, never ahead of it.
  const second = budget.reserve(now, 1);
  assert.equal(second.allowed, true);
  assert.ok((second.waitMs ?? 0) >= 20_000);
  // 496 more fill the rest of the 498 freed slots; the next needs the t0+10s call to age out (30 s).
  assert.equal(budget.reserve(now, 496).allowed, true);
  const atLimit = budget.reserve(now, 1);
  assert.equal(atLimit.allowed, true);
  assert.equal(atLimit.waitMs, 30_000);
  // The next one would wait 40 s: refused, as before, with the usual message.
  const refused = budget.reserve(now, 1);
  assert.equal(refused.allowed, false);
  assert.equal(refused.reason, "budget");
  assert.equal(refused.retryAfter, 40);
  assert.ok(budgetMessage(refused).includes("5-minute budget of 500"));
  // Once the line has cleared, a call goes at once.
  assert.equal(budget.reserve(now + 40_000, 1).waitMs, 0);
});

test("USA-8: a count of 0 checks only the cooldown and records nothing (Origin path)", () => {
  const budget = new RollingBudget(makeMemorySqlStorage());
  const t0 = 1_700_000_000_000;
  assert.equal(budget.reserve(t0, 500).remaining, 0);
  // A full budget does not stop the Origin path, and the check uses no slot.
  const full = budget.reserve(t0 + 1000, 0);
  assert.equal(full.allowed, true);
  assert.equal(budget.reserve(t0 + 2000, 1).reason, "budget");
  // A short government cooldown waits in line; a long one still answers at once.
  budget.observeCooldown(20, t0 + 3000);
  const cooling = budget.reserve(t0 + 4000, 0);
  assert.equal(cooling.allowed, true);
  assert.equal(cooling.waitMs, 19_000);
  assert.equal(cooling.wall, "source");
  budget.observeCooldown(120, t0 + 5000);
  const longCooling = budget.reserve(t0 + 6000, 0);
  assert.equal(longCooling.allowed, false);
  assert.equal(longCooling.reason, "provider");
  assert.equal(longCooling.retryAfter, 119);
  // After the window, count-0 checks left nothing behind.
  assert.equal(budget.reserve(t0 + USASPENDING_WINDOW_MS + 130_000, 1).remaining, USASPENDING_MAX_REQUESTS - 1);
  assert.throws(() => budget.reserve(t0, -1));
});

test("USA-7: budgetRejectedResponse produces valid JSON-RPC error with Retry-After and no-store", async () => {
  const reqBody = new TextEncoder().encode(JSON.stringify({ jsonrpc: "2.0", id: 42, method: "tools/call" })).buffer;
  const res = budgetRejectedResponse(reqBody, {
    allowed: false,
    remaining: 0,
    retryAfter: 45,
    reason: "provider",
  });
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("Retry-After"), "45");
  assert.equal(res.headers.get("X-1102tools-Budget-Remaining"), "0");
  assert.equal(res.headers.get("Cache-Control"), "no-store");
  assert.equal(res.headers.get(PROVIDER_RETRY_AFTER_HEADER), null);
  assert.equal(res.headers.get("X-1102tools-Turned-Away"), null);
  const body = await res.json() as { id: number; result: { isError: boolean; content: Array<{ text: string }> } };
  assert.equal(body.id, 42);
  assert.equal(body.result.isError, true);
  assert.ok(body.result.content[0].text.includes("USAspending API is limiting"));
  assert.ok(budgetMessage({ reason: "budget", retryAfter: 120 }).includes("5-minute budget of 500"));

  // Shared 5-minute budget rejection is marked turned-away so it stays out of tool_error / WATCH
  const budgetRes = budgetRejectedResponse(reqBody, {
    allowed: false,
    remaining: 0,
    retryAfter: 120,
    reason: "budget",
  });
  assert.equal(budgetRes.status, 200);
  assert.equal(budgetRes.headers.get("Retry-After"), "120");
  assert.equal(budgetRes.headers.get(TURNED_AWAY_HEADER), "1");
  const budgetBody = await budgetRes.json() as { id: number; result: { isError: boolean; content: Array<{ text: string }> } };
  assert.equal(budgetBody.id, 42);
  assert.equal(budgetBody.result.isError, true);
  assert.ok(budgetBody.result.content[0].text.includes("5-minute budget of 500"));
});

test("COPY_TOOLS: listed tools skip the cooldown check on the Origin path only", () => {
  assert.equal(isCopyTool(undefined, "search_awards"), false);
  assert.equal(isCopyTool("", "search_awards"), false);
  assert.equal(isCopyTool("search_awards, get_award_count", "search_awards"), true);
  assert.equal(isCopyTool("search_awards, get_award_count", "get_award_count"), true);
  assert.equal(isCopyTool("search_awards", "search_award"), false);
  assert.equal(isCopyTool("search_awards", null), false);
  const indexSource = readFileSync(resolve(import.meta.dirname, "..", "src", "index.ts"), "utf8");
  // The Origin-path cooldown check runs only while a cooldown was seen, and never for copy tools ...
  assert.match(indexSource, /if \(seenCooldown\.active\(\) && !isCopyTool\(\(env as \{COPY_TOOLS\?: string\}\)\.COPY_TOOLS, calledTool\)\) \{\s*const cooling = await gate\(0\);/);
  assert.match(indexSource, /seenCooldown\.note\(seconds\);/);
  // ... while the container fallback still reserves the counted budget (which checks the cooldown).
  assert.ok(indexSource.includes("await gate(toolBudgetCost(calledTool)) ?? fetchWithRetry"));
});

test("CooldownMemo: the Origin path asks the budget DO only while a reported cooldown may run", () => {
  const memo = new CooldownMemo();
  const t0 = 1_000_000;
  assert.equal(memo.active(t0), false);
  memo.note(30, t0);
  assert.equal(memo.active(t0 + 29_000), true);
  memo.note(5, t0 + 1000); // a shorter report never shortens it
  assert.equal(memo.active(t0 + 29_000), true);
  assert.equal(memo.active(t0 + 30_000), false);
  for (const bad of [0, -1, Number.NaN, Number.POSITIVE_INFINITY]) memo.note(bad, t0 + 40_000);
  assert.equal(memo.active(t0 + 40_000), false);
});

test("waitInLine holds the call and logs counts only; the gate waits before forwarding", async () => {
  const logged: string[] = [];
  const original = console.log;
  console.log = (line: string) => { logged.push(line); };
  try {
    const started = Date.now();
    await waitInLine("usaspending", { waitMs: 50, wall: "shared" });
    assert.ok(Date.now() - started >= 45);
    await waitInLine("usaspending", { waitMs: 0 });
  } finally {
    console.log = original;
  }
  assert.deepEqual(logged.map((l) => JSON.parse(l)), [{ event: "waited_in_line", service: "usaspending", wall: "shared", ms: 50 }]);
  const indexSource = readFileSync(resolve(import.meta.dirname, "..", "src", "index.ts"), "utf8");
  assert.ok(indexSource.includes('await waitInLine("usaspending", budget);'));
});

test("a cooldown the Origin reports is noted per isolate, not sent to the container object; it rides the next reservation", () => {
  const indexSource = readFileSync(resolve(import.meta.dirname, "..", "src", "index.ts"), "utf8");
  // The cooldown POST runs only for an answer that did not come from the Origin ...
  assert.match(indexSource, /seenCooldown\.note\(seconds\);[\s\S]{0,600}if \(upstream\.headers\.get\("X-1102tools-Backend"\) !== "origin"\) \{\s*const recordCooldown = backend\.fetch\(`http:\/\/container\.internal\$\{BUDGET_COOLDOWN_PATH\}`/);
  // ... and the noted cooldown is handed to the budget with the next reservation, which records it.
  assert.ok(indexSource.includes("JSON.stringify(seenCooldown.active() ? {count, cooldown: seenCooldown.remainingSeconds()} : {count})"));
  assert.match(indexSource, /parsed\.cooldown > 0\) \{\s*this\.rollingBudget\.observeCooldown\(parsed\.cooldown\);\s*\}\s*return Response\.json\(this\.rollingBudget\.reserve\(Date\.now\(\), count\)\);/);
  const memo = new CooldownMemo();
  const t0 = 2_000_000;
  assert.equal(memo.remainingSeconds(t0), 0);
  memo.note(45, t0);
  assert.equal(memo.remainingSeconds(t0 + 500), 45);
  assert.equal(memo.remainingSeconds(t0 + 44_100), 1);
  assert.equal(memo.remainingSeconds(t0 + 45_000), 0);
});
