import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";

import { publicDocs } from "../src/public-docs.ts";
import { HourlyBudget, budgetMessage, toolBudgetCost } from "../src/hourly-budget.ts";
import { readBounded, withEdgeCache, withinLocalLimit, type EdgeAnswerCache } from "../../shared/edge.ts";

const indexSource = readFileSync(resolve(import.meta.dirname, "..", "src", "index.ts"), "utf8");
const toolsContractPath = resolve(import.meta.dirname, "..", "tools-contract.json");
const toolsContract: Array<{ name: string }> = JSON.parse(
  readFileSync(toolsContractPath, "utf8"),
);

test("tools-contract.json preserves all 9 Regulations.gov tools", () => {
  const names = toolsContract.map((t) => t.name);
  assert.equal(names.length, 9);
  for (const expected of [
    "get_access_status",
    "search_documents",
    "get_document_detail",
    "search_comments",
    "get_comment_detail",
    "search_dockets",
    "get_docket_detail",
    "open_comment_periods",
    "far_case_history",
  ]) {
    assert.ok(names.includes(expected), `Missing tool ${expected} in tools-contract.json`);
  }
});

test("index.ts strips spoofable headers and orders 405 and listenAtEdge before withinLocalLimit", () => {
  assert.ok(indexSource.includes('headers.delete("X-Regulations-Key")'));
  assert.ok(indexSource.includes("sanitizeForwardHeaders(headers"));

  const pos405 = indexSource.indexOf("status: 405");
  const posListen = indexSource.indexOf("listenAtEdge(");
  const posLimit = indexSource.indexOf("withinLocalLimit(request, env, waitUntil, body)");
  assert.ok(pos405 > 0 && posListen > pos405 && posLimit > posListen, "Expected 405 -> listenAtEdge -> withinLocalLimit(body) ordering");
});

test("index.ts passes request to withEdgeCache and logs sanitized errors with logToolCall in catch", () => {
  assert.ok(indexSource.includes("request, waitUntil"));
  assert.ok(indexSource.includes("sanitizeErrorDetail(error, env)"));
  const catchIdx = indexSource.indexOf("} catch (error) {");
  assert.ok(catchIdx > 0);
  const catchBlock = indexSource.slice(catchIdx);
  assert.ok(catchBlock.includes('logToolCall('), "catch block must call logToolCall");
  assert.ok(catchBlock.includes("explainUnavailable("), "catch block must return explainUnavailable");
});

test("withEdgeCache skips caching partial failures (lookups_failed > 0 and posted_comments_error) and non-JSON Accept", async () => {
  const store = new Map<string, Response>();
  const cache: EdgeAnswerCache = {
    async match(key) {
      const hit = store.get(key.url);
      return hit ? hit.clone() : undefined;
    },
    async put(key, response) {
      store.set(key.url, response.clone());
    },
  };

  const makeBody = (name: string) =>
    new TextEncoder().encode(
      JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name, arguments: {} } }),
    ).buffer as ArrayBuffer;

  const jsonReq = new Request("https://regulations-gov.1102tools.com/mcp", {
    method: "POST",
    headers: { Accept: "application/json, text/event-stream" },
  });

  // 1. lookups_failed > 0 must not be stored in edge cache
  await withEdgeCache(
    makeBody("search_comments"),
    { service: "regulations-gov", ttl: {}, defaultTtl: 900, request: jsonReq, cache },
    async () =>
      new Response(
        JSON.stringify({
          jsonrpc: "2.0",
          id: 1,
          result: {
            content: [{ type: "text", text: '{"organization_lookup":{"lookups_failed":2}}' }],
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
  );
  assert.equal(store.size, 0);

  // 2. posted_comments_error must not be stored in edge cache
  await withEdgeCache(
    makeBody("far_case_history"),
    { service: "regulations-gov", ttl: {}, defaultTtl: 900, request: jsonReq, cache },
    async () =>
      new Response(
        JSON.stringify({
          jsonrpc: "2.0",
          id: 1,
          result: {
            content: [{ type: "text", text: '{"posted_comments_error":"Comment count unavailable"}' }],
            structuredContent: { posted_comments_error: "Comment count unavailable" },
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
  );
  assert.equal(store.size, 0);

  // 3. Accept omitting application/json bypasses edge cache
  const sseOnlyReq = new Request("https://regulations-gov.1102tools.com/mcp", {
    method: "POST",
    headers: { Accept: "text/event-stream" },
  });
  let originCalls = 0;
  await withEdgeCache(
    makeBody("get_docket_detail"),
    { service: "regulations-gov", ttl: { get_docket_detail: 21600 }, defaultTtl: 900, request: sseOnlyReq, cache },
    async () => {
      originCalls += 1;
      return new Response("Not Acceptable", { status: 406 });
    },
  );
  assert.equal(originCalls, 1);
  assert.equal(store.size, 0);
});

test("publicDocs serves required legal and verification routes", () => {
  assert.ok(publicDocs["/privacy"]?.includes("Regulations.gov"));
  assert.ok(publicDocs["/support"]?.includes("1102tools"));
  assert.ok(publicDocs["/terms"]?.includes("Regulations.gov"));
  assert.ok(publicDocs["/.well-known/openai-apps-challenge"]);
});

test("REG-2: withinLocalLimit with pre-read body succeeds for AI platform IPs after readBounded drains request.body", async () => {
  const payload = JSON.stringify({
    jsonrpc: "2.0",
    id: 1,
    method: "tools/call",
    params: {
      name: "search_documents",
      arguments: { search_term: "cybersecurity" },
      _meta: { "openai/subject": "user-abc-123" },
    },
  });
  const req = new Request("https://regulations-gov.1102tools.com/mcp", {
    method: "POST",
    headers: { "Content-Type": "application/json", "CF-Connecting-IP": "160.79.104.1" },
    body: payload,
  });
  const body = await readBounded(req);
  assert.ok(body !== null);
  assert.equal(req.bodyUsed, true);

  const seenKeys: string[] = [];
  const env = {
    REQUEST_LIMITER: { async limit({ key }: { key: string }) { seenKeys.push(`req:${key}`); return { success: true }; } },
    AI_LIMITER: { async limit({ key }: { key: string }) { seenKeys.push(`ai:${key}`); return { success: true }; } },
  };
  const allowed = await withinLocalLimit(req, env, undefined, body);
  assert.equal(allowed, true);
  assert.equal(seenKeys[0], "ai:160.79.104.1");
  assert.ok(seenKeys[1]?.startsWith("req:chatgpt-user:"));
});

test("REG-6: withEdgeCache isolates 2026-07-28 vs handshake protocol versions and checks mcp-method/mcp-name", async () => {
  const store = new Map<string, Response>();
  const cache: EdgeAnswerCache = {
    async match(key) {
      const hit = store.get(key.url);
      return hit ? hit.clone() : undefined;
    },
    async put(key, response) {
      store.set(key.url, response.clone());
    },
  };
  const body = new TextEncoder().encode(
    JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "get_docket_detail", arguments: { docket_id: "FAR-2023-0008" } } }),
  ).buffer as ArrayBuffer;

  let calls = 0;
  const origin = async () => {
    calls += 1;
    return new Response(
      JSON.stringify({ jsonrpc: "2.0", id: 1, result: { content: [{ type: "text", text: `{"ok":${calls}}` }] } }),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  };

  const legacyReq = new Request("https://regulations-gov.1102tools.com/mcp", {
    method: "POST",
    headers: { Accept: "application/json", "MCP-Protocol-Version": "2025-11-25" },
  });
  const v2026Req = new Request("https://regulations-gov.1102tools.com/mcp", {
    method: "POST",
    headers: {
      Accept: "application/json",
      "MCP-Protocol-Version": "2026-07-28",
      "mcp-method": "tools/call",
      "mcp-name": "get_docket_detail",
    },
  });

  await withEdgeCache(body, { service: "regulations-gov", ttl: { get_docket_detail: 21600 }, defaultTtl: 900, request: legacyReq, cache }, origin);
  const r2 = await withEdgeCache(body, { service: "regulations-gov", ttl: { get_docket_detail: 21600 }, defaultTtl: 900, request: v2026Req, cache }, origin);
  assert.equal(r2.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(calls, 2);
});

test("REG-7: HourlyBudget coordinates shared hourly cap and provider 429 cooldown across Origin and Container", () => {
  // Minimal in-memory SQLite-like storage mock for HourlyBudget unit testing.
  let attempts: number[] = [];
  let cooldownUntil = 0;
  const storage = {
    transactionSync<T>(fn: () => T): T {
      return fn();
    },
    sql: {
      exec(query: string, ...args: unknown[]) {
        if (query.startsWith("CREATE TABLE")) return { one: () => ({}) };
        if (query.startsWith("DELETE FROM reg_hourly_attempts_v1")) {
          const cutoff = Number(args[0]);
          attempts = attempts.filter((t) => t > cutoff);
          return { one: () => ({}) };
        }
        if (query.startsWith("SELECT COUNT(*)")) {
          return { one: () => ({ count: attempts.length, oldest: attempts[0] ?? null }) };
        }
        if (query.startsWith("SELECT COALESCE(MAX(until_ms)")) {
          return { one: () => ({ until_ms: cooldownUntil }) };
        }
        if (query.startsWith("SELECT started_ms FROM reg_hourly_attempts_v1")) {
          const offset = Number(args[0]);
          const sorted = [...attempts].sort((a, b) => a - b);
          return { one: () => ({ started_ms: sorted[offset] }) };
        }
        if (query.startsWith("INSERT INTO reg_hourly_attempts_v1")) {
          attempts.push(Number(args[0]));
          return { one: () => ({}) };
        }
        if (query.startsWith("INSERT INTO reg_provider_cooldown_v1")) {
          cooldownUntil = Math.max(cooldownUntil, Number(args[0]));
          return { one: () => ({}) };
        }
        throw new Error(`Unexpected query: ${query}`);
      },
    },
  };

  assert.equal(toolBudgetCost("get_access_status"), 0);
  assert.equal(toolBudgetCost("far_case_history"), 2);
  assert.equal(toolBudgetCost("search_documents"), 1);

  const budget = new HourlyBudget(storage as unknown as Parameters<typeof HourlyBudget>[0], 3);
  const now = 1_000_000_000;
  assert.equal(budget.reserve(now, 2).remaining, 1);
  const over = budget.reserve(now + 1000, 2);
  assert.equal(over.allowed, false);
  assert.equal(over.reason, "hourly");
  assert.ok(budgetMessage(over, 3).includes("shared hourly budget of 3 calls"));

  budget.observeCooldown(120, now + 2000);
  const cooled = budget.reserve(now + 3000, 1);
  assert.equal(cooled.allowed, false);
  assert.equal(cooled.reason, "provider");
  assert.ok(budgetMessage(cooled).includes("is limiting requests right now"));

  assert.ok(indexSource.includes("/__budget/reserve"));
  assert.ok(indexSource.includes("/__budget/cooldown"));
  assert.ok(indexSource.includes("X-1102tools-Provider-Retry-After"));
});
