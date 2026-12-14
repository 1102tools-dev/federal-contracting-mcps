import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";

import { publicDocs } from "../src/public-docs.ts";
import { withEdgeCache, type EdgeAnswerCache } from "../../shared/edge.ts";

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
  assert.ok(indexSource.includes('headers.delete("X-1102tools-Monitor")'));
  assert.ok(indexSource.includes('headers.delete("X-Regulations-Key")'));
  assert.ok(indexSource.includes('headers.delete("X-Origin-Auth")'));

  const pos405 = indexSource.indexOf("status: 405");
  const posListen = indexSource.indexOf("listenAtEdge(");
  const posLimit = indexSource.indexOf("withinLocalLimit(");
  assert.ok(pos405 > 0 && posListen > pos405 && posLimit > posListen, "Expected 405 -> listenAtEdge -> withinLocalLimit ordering");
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
