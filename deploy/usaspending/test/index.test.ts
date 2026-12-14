import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";

import { DEFAULT_CACHE_TTL, USASPENDING_CACHE_TTL } from "../src/cache-ttl.ts";
import { publicDocs } from "../src/public-docs.ts";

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

test("index.ts wires DEFAULT_CACHE_TTL and USASPENDING_CACHE_TTL into withEdgeCache", () => {
  const indexSource = readFileSync(resolve(import.meta.dirname, "..", "src", "index.ts"), "utf8");
  assert.ok(indexSource.includes("ttl: USASPENDING_CACHE_TTL"));
  assert.ok(indexSource.includes("defaultTtl: DEFAULT_CACHE_TTL"));
  assert.ok(!indexSource.includes("defaultTtl: 7200"));
});
