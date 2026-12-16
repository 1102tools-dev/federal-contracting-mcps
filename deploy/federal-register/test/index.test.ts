import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";

import {
  DEFAULT_CACHE_TTL,
  FEDERAL_REGISTER_CACHE_TTL,
  easternDateVariant,
} from "../src/cache-ttl.ts";
import { publicDocs } from "../src/public-docs.ts";
import { withEdgeCache, type EdgeAnswerCache } from "../../shared/edge.ts";

const toolsContractPath = resolve(import.meta.dirname, "..", "tools-contract.json");
const toolsContract: { tools?: Array<{ name: string }> } = JSON.parse(
  readFileSync(toolsContractPath, "utf8"),
);
const knownTools = new Set((toolsContract.tools ?? []).map((t) => t.name));

test("FEDERAL_REGISTER_CACHE_TTL aligns get_public_inspection to 600s and matches contract", () => {
  assert.equal(DEFAULT_CACHE_TTL, 3600);
  assert.equal(FEDERAL_REGISTER_CACHE_TTL.get_document, 43200);
  assert.equal(FEDERAL_REGISTER_CACHE_TTL.get_documents_batch, 43200);
  assert.equal(FEDERAL_REGISTER_CACHE_TTL.list_agencies, 43200);
  assert.equal(FEDERAL_REGISTER_CACHE_TTL.get_public_inspection, 600);

  for (const [tool, ttl] of Object.entries(FEDERAL_REGISTER_CACHE_TTL)) {
    assert.ok(ttl > 0, `Expected ${tool} TTL to be positive`);
    if (knownTools.size > 0) {
      assert.ok(knownTools.has(tool), `Cache TTL entry ${tool} is not in tools-contract.json`);
    }
  }
});

test("easternDateVariant formats America/New_York date across UTC midnight", () => {
  // 2026-12-15 03:30 UTC is 2026-12-14 22:30 EST
  assert.equal(easternDateVariant(new Date("2026-12-15T03:30:00Z")), "2026-12-14");
  // 2026-12-15 05:00 UTC is 2026-12-15 00:00 EST
  assert.equal(easternDateVariant(new Date("2026-12-15T05:00:00Z")), "2026-12-15");
  // 2026-07-15 03:30 UTC is 2026-07-14 23:30 EDT
  assert.equal(easternDateVariant(new Date("2026-07-15T03:30:00Z")), "2026-07-14");
});

test("publicDocs privacy notice reflects 10-minute public inspection edge cache TTL", () => {
  const privacy = publicDocs["/privacy"];
  assert.ok(privacy && privacy.includes("10 minutes"), "Expected /privacy to document 10-minute public inspection TTL");
  assert.ok(!privacy.includes("15 minutes"), "Stale 15-minute public inspection TTL text still present in /privacy");
  assert.ok(publicDocs["/support"]?.includes("1102tools"));
  assert.ok(publicDocs["/terms"]?.includes("Federal Register"));
  assert.ok(publicDocs["/.well-known/openai-apps-challenge"]);
});

test("index.ts wires FEDERAL_REGISTER_CACHE_TTL, easternDateVariant, and request into withEdgeCache", () => {
  const indexSource = readFileSync(resolve(import.meta.dirname, "..", "src", "index.ts"), "utf8");
  assert.ok(indexSource.includes("ttl: FEDERAL_REGISTER_CACHE_TTL"));
  assert.ok(indexSource.includes("defaultTtl: DEFAULT_CACHE_TTL"));
  assert.ok(indexSource.includes("variant: easternDateVariant()"));
  assert.ok(/\brequest\b/.test(indexSource));
});

test("withEdgeCache isolates keys by Eastern date variant and skips includes_sub_agencies=false", async () => {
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
    JSON.stringify({
      jsonrpc: "2.0",
      id: 1,
      method: "tools/call",
      params: { name: "open_comment_periods", arguments: { agencies: ["defense-department"] } },
    }),
  ).buffer;

  let originCalls = 0;
  const okResponse = () => {
    originCalls += 1;
    return Promise.resolve(
      new Response(JSON.stringify({ jsonrpc: "2.0", id: 1, result: { content: [{ type: "text", text: '{"as_of":"ok"}' }] } }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
  };

  const req = new Request("https://federal-register.1102tools.com/mcp", {
    method: "POST",
    headers: { Accept: "application/json" },
  });

  const r1 = await withEdgeCache(
    body,
    { service: "federal-register", ttl: FEDERAL_REGISTER_CACHE_TTL, defaultTtl: DEFAULT_CACHE_TTL, variant: "2026-12-14", request: req, cache },
    okResponse,
  );
  assert.equal(r1.headers.get("X-1102tools-Cache"), "miss");

  const r2 = await withEdgeCache(
    body,
    { service: "federal-register", ttl: FEDERAL_REGISTER_CACHE_TTL, defaultTtl: DEFAULT_CACHE_TTL, variant: "2026-12-14", request: req, cache },
    okResponse,
  );
  assert.equal(r2.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(originCalls, 1);

  const r3 = await withEdgeCache(
    body,
    { service: "federal-register", ttl: FEDERAL_REGISTER_CACHE_TTL, defaultTtl: DEFAULT_CACHE_TTL, variant: "2026-12-15", request: req, cache },
    okResponse,
  );
  assert.equal(r3.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(originCalls, 2);

  // Degraded get_public_inspection (includes_sub_agencies: false) must not be stored in L1 edge cache.
  const piBody = new TextEncoder().encode(
    JSON.stringify({
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: { name: "get_public_inspection", arguments: { agency_filter: "defense" } },
    }),
  ).buffer;

  let piCalls = 0;
  const degradedPi = () => {
    piCalls += 1;
    return Promise.resolve(
      new Response(
        JSON.stringify({
          jsonrpc: "2.0",
          id: 2,
          result: {
            content: [{ type: "text", text: JSON.stringify({ filters_applied: { includes_sub_agencies: false } }) }],
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
  };

  await withEdgeCache(
    piBody,
    { service: "federal-register", ttl: FEDERAL_REGISTER_CACHE_TTL, defaultTtl: DEFAULT_CACHE_TTL, variant: "2026-12-14", request: req, cache },
    degradedPi,
  );
  await withEdgeCache(
    piBody,
    { service: "federal-register", ttl: FEDERAL_REGISTER_CACHE_TTL, defaultTtl: DEFAULT_CACHE_TTL, variant: "2026-12-14", request: req, cache },
    degradedPi,
  );
  assert.equal(piCalls, 2);
});

test("FR-2 & FR-4: index.ts orders 405 -> readBounded -> listenAtEdge -> withinLocalLimit(body), strips spoofable headers, and logs unavailable errors", () => {
  const indexSource = readFileSync(resolve(import.meta.dirname, "..", "src", "index.ts"), "utf8");
  const pos405 = indexSource.indexOf("status: 405");
  const posRead = indexSource.indexOf("readBounded(request)");
  const posListen = indexSource.indexOf("listenAtEdge(");
  const posLimit = indexSource.indexOf("withinLocalLimit(request, env, waitUntil, body)");
  assert.ok(pos405 > 0 && posRead > pos405 && posListen > posRead && posLimit > posListen);
  assert.ok(indexSource.includes('rateLimited(request, "Federal Register", 20, waitUntil, body)'));
  assert.ok(indexSource.includes("sanitizeForwardHeaders(headers"));
  const catchIdx = indexSource.indexOf("} catch (error) {");
  assert.ok(catchIdx > 0);
  const catchBlock = indexSource.slice(catchIdx);
  assert.ok(catchBlock.includes("logToolCall("));
  assert.ok(catchBlock.includes("explainUnavailable("));
});

test("FR-6: withEdgeCache isolates 2026-07-28 vs handshake protocol versions alongside easternDateVariant", async () => {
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
    JSON.stringify({
      jsonrpc: "2.0",
      id: 1,
      method: "tools/call",
      params: { name: "search_documents", arguments: { term: "far" } },
    }),
  ).buffer;

  let calls = 0;
  const origin = () => {
    calls += 1;
    return Promise.resolve(
      new Response(JSON.stringify({ jsonrpc: "2.0", id: 1, result: { content: [{ type: "text", text: `{"call":${calls}}` }] } }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
  };

  const legacyReq = new Request("https://federal-register.1102tools.com/mcp", {
    method: "POST",
    headers: { Accept: "application/json", "MCP-Protocol-Version": "2025-11-25" },
  });
  const v2026Req = new Request("https://federal-register.1102tools.com/mcp", {
    method: "POST",
    headers: {
      Accept: "application/json",
      "MCP-Protocol-Version": "2026-07-28",
      "mcp-method": "tools/call",
      "mcp-name": "search_documents",
    },
  });
  const v2026BadReq = new Request("https://federal-register.1102tools.com/mcp", {
    method: "POST",
    headers: { Accept: "application/json", "MCP-Protocol-Version": "2026-07-28" },
  });

  const rLegacy1 = await withEdgeCache(body, { service: "federal-register", ttl: FEDERAL_REGISTER_CACHE_TTL, defaultTtl: DEFAULT_CACHE_TTL, variant: "2026-12-14", request: legacyReq, cache }, origin);
  assert.equal(rLegacy1.headers.get("X-1102tools-Cache"), "miss");

  // 2026-07-28 must NOT hit legacy cache entry.
  const r2026 = await withEdgeCache(body, { service: "federal-register", ttl: FEDERAL_REGISTER_CACHE_TTL, defaultTtl: DEFAULT_CACHE_TTL, variant: "2026-12-14", request: v2026Req, cache }, origin);
  assert.equal(r2026.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(calls, 2);

  // 2026-07-28 without mcp-method/mcp-name must bypass cache.
  await withEdgeCache(body, { service: "federal-register", ttl: FEDERAL_REGISTER_CACHE_TTL, defaultTtl: DEFAULT_CACHE_TTL, variant: "2026-12-14", request: v2026BadReq, cache }, origin);
  assert.equal(calls, 3);
});

test("HTTP edge polish: HEAD publicDocs, Allow: GET on /health 405, and X-1102tools-Cache preserved", () => {
  const indexSource = readFileSync(resolve(import.meta.dirname, "..", "src", "index.ts"), "utf8");
  assert.ok(indexSource.includes('request.method === "GET" || request.method === "HEAD"'));
  assert.ok(indexSource.includes('request.method === "HEAD" ? null : publicDocs[url.pathname]'));
  assert.ok(indexSource.includes('{status: 405, headers: {Allow: "GET"}}'));
  assert.ok(indexSource.includes('explained.headers.set("X-1102tools-Cache", cacheTag)'));
});
