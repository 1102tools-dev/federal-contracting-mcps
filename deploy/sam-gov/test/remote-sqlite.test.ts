import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import test from "node:test";
import worker, {failureCategory, handleMessage, resolveHistoryDbs, type CallTrace} from "../src/index.ts";
import {handleExplorerApi} from "../src/explorer-api.ts";
import {ARCHIVE_PROBE_SQL, createRemoteHistoryDb, HistoryOriginError} from "../src/remote-sqlite.ts";
import {getDataStatus, getOpportunity, searchOpportunities, summarizeOpportunities, type Database} from "../src/tools.ts";

const ACTIVE_SCHEMA = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");
const HISTORY_SCHEMA = readFileSync(new URL("../history-schema.sql", import.meta.url), "utf8");
const ENTITY_SCHEMA = readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8");
const NAME_INDEX_SCHEMA = readFileSync(new URL("../name-index-schema.sql", import.meta.url), "utf8");
const NOW = new Date("2026-12-15T12:00:00Z");

function sqliteDb(schema: string): {raw: DatabaseSync; db: Database} {
  const raw = new DatabaseSync(":memory:");
  raw.exec(schema);
  const db: Database = {
    prepare(sql: string) {
      return {
        bind(...values: unknown[]) {
          return {
            async all<T = Record<string, unknown>>() {
              return {results: raw.prepare(sql).all(...(values as any[])) as T[]};
            },
          };
        },
      };
    },
    async batch(statements) {
      const out: {results: any[]}[] = [];
      for (const s of statements) out.push(await s.all());
      return out;
    },
  };
  return {raw, db};
}

function seedActive(raw: DatabaseSync) {
  raw.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run("file_date", JSON.stringify("2026-12-15"));
  raw.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run("loaded_at", JSON.stringify("2026-12-15T06:20:00Z"));
  raw.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run("notices", JSON.stringify(1));
  raw.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run("latest_versions", JSON.stringify(1));
  raw.prepare(
    `INSERT INTO opportunities (
      notice_id, title, solicitation_number, department, posted_at, posted_date,
      notice_type, base_type, set_aside_code, set_aside, response_deadline, response_deadline_utc,
      naics_code, office_state, description, is_latest, row_hash
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'h1')`
  ).run(
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "Active Zero Trust Modernization",
    "SOL-LIVE-1",
    "DEPT OF DEFENSE",
    "2026-12-14 10:00:00",
    "2026-12-14",
    "Solicitation",
    "Solicitation",
    "SBA",
    "Total Small Business",
    "2027-01-15T17:00:00-05:00",
    "2027-01-15T22:00:00Z",
    "541512",
    "VA",
    "Active cloud zero trust solicitation",
  );
}

function seedUnifiedHistory(raw: DatabaseSync) {
  const statusRows: [string, unknown][] = [
    ["file_date", "2026-12-15"],
    ["loaded_at", "2026-12-15T06:25:00Z"],
    ["retention_window", "6 years rolling"],
    ["retention_cutoff_posted_date", "2020-12-15"],
    ["archived_notices", 2],
    ["latest_versions", 2],
    ["earliest_posted_date", "2021-03-10"],
    ["latest_posted_date", "2026-12-14"],
    ["changes_tracked_since", "2026-12-09"],
    ["logged_changes_count", 0],
  ];
  for (const [k, v] of statusRows) {
    raw.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  }
  const ins = raw.prepare(
    `INSERT INTO archived_opportunities (
      notice_id, title, solicitation_number, department, posted_at, posted_date,
      notice_type, base_type, archived_on, set_aside_code, set_aside, naics_code,
      office_state, description, is_latest, source_file, row_hash
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)`
  );
  // Intentional overlap with active notice to test live-wins deduplication in searchOpportunities
  ins.run(
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "Active Zero Trust Modernization (stale archive copy)",
    "SOL-LIVE-1",
    "DEPT OF DEFENSE",
    "2026-12-14 10:00:00",
    "2026-12-14",
    "Solicitation",
    "Solicitation",
    "2026-12-14",
    "SBA",
    "Total Small Business",
    "541512",
    "VA",
    "Active cloud zero trust solicitation",
    "ContractOpportunitiesFullCSV.csv:2026-12-14",
    "h1",
  );
  // Year-5 archived notice (from 2021) in the unified 6-year DB
  ins.run(
    "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "Historical Year 5 Zero Trust Award",
    "SOL-2021-9",
    "DEPT OF VETERANS AFFAIRS",
    "2021-03-10 09:00:00",
    "2021-03-10",
    "Award Notice",
    "Award Notice",
    "2021-04-01",
    "SDVOSBC",
    "SDVOSB",
    "541512",
    "DC",
    "Archived year 5 zero trust award",
    "FY2021_archived_opportunities.csv",
    "h2",
  );
}

function makeMockOriginFetch(histRaw: DatabaseSync, expectedSecret: string, calls: {url: string; auth: string | null; body: any}[]) {
  return (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const headers = new Headers(init?.headers);
    const auth = headers.get("X-Origin-Auth");
    const body = JSON.parse(String(init?.body ?? "{}"));
    calls.push({url, auth, body});
    if (auth !== expectedSecret) {
      return new Response("Forbidden", {status: 403});
    }
    if (Array.isArray(body.batch)) {
      const batch = body.batch.map((item: {sql: string; params?: unknown[]}) => ({
        results: histRaw.prepare(item.sql).all(...((item.params ?? []) as any[])),
      }));
      return new Response(JSON.stringify({batch}), {status: 200, headers: {"Content-Type": "application/json"}});
    }
    const results = histRaw.prepare(body.sql).all(...((body.params ?? []) as any[]));
    return new Response(JSON.stringify({results}), {status: 200, headers: {"Content-Type": "application/json"}});
  }) as typeof fetch;
}

test("RemoteSqliteDatabase sends X-Origin-Auth, executes single & batch queries, and reports 6-year window", async () => {
  const act = sqliteDb(ACTIVE_SCHEMA);
  const hist = sqliteDb(HISTORY_SCHEMA);
  seedActive(act.raw);
  seedUnifiedHistory(hist.raw);

  const calls: {url: string; auth: string | null; body: any}[] = [];
  const remoteHist = createRemoteHistoryDb("https://sam-history-origin.1102tools.com/", "top-secret-token", {
    fetchImpl: makeMockOriginFetch(hist.raw, "top-secret-token", calls),
  });
  assert.equal(remoteHist.retentionYears, 6);

  // 1. searchOpportunities: deduplicates overlapping live+archive notice (live wins!) and reports 6-year window
  const search = await searchOpportunities(act.db, {keywords: "zero trust", include_archived: true}, NOW, remoteHist, undefined);
  assert.equal(search.results.length, 2);
  const liveItem = search.results.find(r => r.notice_id === "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
  const archItem = search.results.find(r => r.notice_id === "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");
  assert.equal(liveItem?.archived, undefined);
  assert.equal(archItem?.archived, true);
  assert.ok(calls.some(c => c.url === "https://sam-history-origin.1102tools.com/query" && c.auth === "top-secret-token" && Array.isArray(c.body.batch)));

  // 2. Empty active search note and not-found getOpportunity both say 6-year (not 3-year) on single unified DB
  const emptyActive = await searchOpportunities(act.db, {keywords: "nonexistentxyz123"}, NOW, remoteHist, undefined);
  assert.match(emptyActive.notes.join(" "), /6-year archive/);
  const missing = await getOpportunity(act.db, {notice_id: "ffffffffffffffffffffffffffffffff"}, NOW, remoteHist, undefined);
  assert.equal(missing.found, false);
  assert.match(String(missing.message), /6-year history window/);

  // 3. summarizeOpportunities reports 6-year window on single unified DB
  const sum = await summarizeOpportunities(act.db, {group_by: "posted_month", include_archived: true}, NOW, remoteHist, undefined);
  assert.match(sum.notes.join(" "), /6-year history window/);

  // 4. getDataStatus (unmirrored fallback) reports 6 years rolling on single unified DB
  const st = await getDataStatus(act.db, {}, NOW, remoteHist, undefined) as any;
  assert.equal(st.history.retention_window, "6 years rolling");
  assert.match(st.coverage, /rolling 6-year archive/);
});

test("RemoteSqliteDatabase classifies timeout, HTTP 5xx, and network errors without leaking secrets", async () => {
  const timeoutDb = createRemoteHistoryDb("https://sam-history-origin.1102tools.com", "secret-val", {
    fetchImpl: (async () => new Response("Gateway Timeout", {status: 504})) as typeof fetch,
  });
  await assert.rejects(
    () => timeoutDb.prepare("SELECT 1").bind().all(),
    (err: unknown) => {
      assert.ok(err instanceof HistoryOriginError);
      assert.equal(err.category, "history_origin_timeout");
      assert.equal(failureCategory(err), "history_origin_timeout");
      assert.ok(!err.message.includes("secret-val"));
      return true;
    },
  );

  const abortDb = createRemoteHistoryDb("https://sam-history-origin.1102tools.com", "secret-val", {
    fetchImpl: (async () => {
      const e = new Error("The operation timed out");
      e.name = "TimeoutError";
      throw e;
    }) as typeof fetch,
  });
  await assert.rejects(
    () => abortDb.prepare("SELECT 1").bind().all(),
    (err: unknown) => err instanceof HistoryOriginError && err.category === "history_origin_timeout",
  );

  const errDb = createRemoteHistoryDb("https://sam-history-origin.1102tools.com", "secret-val", {
    fetchImpl: (async () => new Response("Service Unavailable", {status: 503})) as typeof fetch,
  });
  await assert.rejects(
    () => errDb.prepare("SELECT 1").bind().all(),
    (err: unknown) => err instanceof HistoryOriginError && err.category === "history_origin_http",
  );

  // Active getOpportunity degrades gracefully with explicit note when remote origin is down;
  // archived-only lookup propagates error instead of returning false not-found.
  const act = sqliteDb(ACTIVE_SCHEMA);
  seedActive(act.raw);
  const liveDuringOutage = await getOpportunity(act.db, {notice_id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}, NOW, errDb, undefined) as any;
  assert.equal(liveDuringOutage.found, true);
  assert.match(liveDuringOutage.notes.join(" "), /temporarily unavailable/i);

  await assert.rejects(
    () => getOpportunity(act.db, {notice_id: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}, NOW, errDb, undefined),
    (err: unknown) => err instanceof HistoryOriginError,
  );
  await assert.rejects(
    () => searchOpportunities(act.db, {keywords: "zero trust", include_archived: true}, NOW, errDb, undefined),
    (err: unknown) => err instanceof HistoryOriginError,
  );
});

test("resolveHistoryDbs switches cleanly between origin and D1 and /health exposes history_backend", async () => {
  const act = sqliteDb(ACTIVE_SCHEMA);
  seedActive(act.raw);

  const originResolved = resolveHistoryDbs({
    DB: act.db,
    ENTITY_DB: act.db,
    HISTORY_DB: act.db,
    HISTORY_DB_OLDER: act.db,
    HISTORY_ORIGIN_URL: "https://sam-history-origin.1102tools.com",
    ORIGIN_SECRET: "sec",
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  });
  assert.equal(originResolved.backend, "origin");
  assert.equal(originResolved.historyDb?.retentionYears, 6);
  assert.equal(originResolved.historyDbOlder, undefined);

  const d1Resolved = resolveHistoryDbs({
    DB: act.db,
    ENTITY_DB: act.db,
    HISTORY_DB: act.db,
    HISTORY_DB_OLDER: act.db,
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  });
  assert.equal(d1Resolved.backend, "d1");
  assert.ok(d1Resolved.historyDb);
  assert.ok(d1Resolved.historyDbOlder);

  const healthRes = await worker.fetch(new Request("https://sam.1102tools.com/health"), {
    DB: act.db,
    ENTITY_DB: act.db,
    HISTORY_ORIGIN_URL: "https://sam-history-origin.1102tools.com",
    ORIGIN_SECRET: "sec",
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  });
  assert.equal(healthRes.status, 200);
  assert.equal(healthRes.headers.get("X-1102tools-History-Backend"), "origin");
  const body = await healthRes.json() as any;
  assert.equal(body.status, "ok");
});

test("QA P0/P1 regressions: mismatched 2-shard bounds never hide Years 4-6, and degraded get_opportunity avoids double-timeout and skips cache", async () => {
  const act = sqliteDb(ACTIVE_SCHEMA);
  const hist = sqliteDb(HISTORY_SCHEMA);
  seedActive(act.raw);
  seedUnifiedHistory(hist.raw);

  // Seed a stale 2-shard archive_history_meta where shard_bounds[0].minDate is 2024-01-01
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?)").run(
    "archive_history_meta",
    JSON.stringify({
      retention_window: "6 years rolling",
      retention_cutoff_posted_date: "2020-12-15",
      archived_notices: 2,
      archived_latest_versions: 2,
      earliest_posted_date: "2021-03-10",
      latest_posted_date: "2026-12-14",
      loaded_at: "2026-12-15T06:25:00Z",
      shard_bounds: [
        {minDate: "2024-01-01", maxDate: "2026-12-14"},
        {minDate: "2021-01-01", maxDate: "2023-12-31"},
      ],
    }),
  );

  // Use mock origin fetch via Explorer API with posted_to=2022-12-31 -> must still find the 2021 notice!
  const calls: {url: string; auth: string | null; body: any}[] = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = makeMockOriginFetch(hist.raw, "sec", calls);
  try {
    const searchRes = await worker.fetch(
      new Request("https://sam.1102tools.com/api/explorer/search?scope=archived&posted_to=2022-12-31"),
      {
        DB: act.db,
        ENTITY_DB: act.db,
        HISTORY_ORIGIN_URL: "https://sam-history-origin.1102tools.com",
        ORIGIN_SECRET: "sec",
        REQUEST_LIMITER: {limit: async () => ({success: true})},
      },
    );
    assert.equal(searchRes.status, 200);
    assert.equal(searchRes.headers.get("X-1102tools-History-Backend"), "origin");
    const searchBody = await searchRes.json() as any;
    assert.equal(searchBody.total_matches, 1);
    assert.equal(searchBody.opportunities[0].notice_id, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb");
  } finally {
    globalThis.fetch = origFetch;
  }

  // Seed archive_loaded_stamp (mirroring production) so loadStamp stays on active D1
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?)").run(
    "archive_loaded_stamp",
    JSON.stringify([JSON.stringify("2026-12-15T06:25:00Z"), null]),
  );

  // Degraded get_opportunity during origin timeout: must hit origin only ONCE (no 16s double timeout) and must NOT cache!
  let failCalls = 0;
  let cachePuts = 0;
  const fakeCache = {
    async match() { return undefined; },
    async put() { cachePuts++; },
  };
  globalThis.fetch = (async () => {
    failCalls++;
    return new Response("Gateway Timeout", {status: 504});
  }) as typeof fetch;
  try {
    const mcpRes = await worker.fetch(
      new Request("https://sam.1102tools.com/mcp", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 1,
          method: "tools/call",
          params: {name: "get_opportunity", arguments: {notice_id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}},
        }),
      }),
      {
        DB: act.db,
        ENTITY_DB: act.db,
        HISTORY_ORIGIN_URL: "https://sam-history-origin.1102tools.com",
        ORIGIN_SECRET: "sec",
        ANSWER_CACHE: fakeCache,
        REQUEST_LIMITER: {limit: async () => ({success: true})},
      },
    );
    assert.equal(mcpRes.status, 200);
    const rpc = await mcpRes.json() as any;
    assert.equal(rpc.result.structuredContent.found, true);
    assert.equal(failCalls, 1);
    assert.equal(cachePuts, 0);
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("MCP P1 regressions: formatRelatedItem allowlist, degraded search_entities skip cache, and string include_archived stamp/scope", async () => {
  // 1. get_opportunity by solicitation_number must not leak raw DB/CTE columns into related_notices
  const act = sqliteDb(ACTIVE_SCHEMA);
  const hist = sqliteDb(HISTORY_SCHEMA);
  seedActive(act.raw);
  seedUnifiedHistory(hist.raw);
  hist.raw.prepare(
    `INSERT INTO archived_opportunities (
      notice_id, title, solicitation_number, department, posted_at, posted_date,
      notice_type, base_type, archived_on, award_number, awardee, award_amount,
      description, is_latest, source_file, row_hash
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)`
  ).run(
    "cccccccccccccccccccccccccccccccc",
    "Prior Archived Award on Same Sol",
    "SOL-LIVE-1",
    "DEPT OF DEFENSE",
    "2026-11-01 09:00:00",
    "2026-11-01",
    "Award Notice",
    "Award Notice",
    "2026-11-15",
    "W91234-26-C-0001",
    "ACME CORP",
    1250000,
    "HUGE ARCHIVED DESCRIPTION THAT MUST NOT LEAK",
    "FY2027_archived_opportunities.csv",
    "h3",
  );
  // Remove overlapping live notice_id from archive so histHit returns the sibling row (cccccccc...)
  hist.raw.prepare("DELETE FROM archived_opportunities WHERE notice_id = ?").run("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");

  const opp = await getOpportunity(act.db, {solicitation_number: "SOL-LIVE-1"}, NOW, hist.db, undefined) as any;
  assert.equal(opp.found, true);
  assert.equal(opp.notice_id, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa");
  assert.equal(opp.related_notices.length, 1);
  const rel = opp.related_notices[0];
  assert.deepEqual(Object.keys(rel).sort(), [
    "archived",
    "archived_on",
    "award_amount",
    "award_number",
    "awardee",
    "latest_version",
    "link",
    "notice_id",
    "notice_type",
    "posted_date",
    "response_deadline",
    "title",
  ]);
  assert.equal(rel.notice_id, "cccccccccccccccccccccccccccccccc");
  assert.equal(rel.archived, true);
  assert.equal(rel.award_number, "W91234-26-C-0001");
  assert.equal("description" in rel, false);
  assert.equal("related_json" in rel, false);
  assert.equal("row_hash" in rel, false);

  // 2. search_entities degraded close-name suggestions (possibleMatchDegraded: true) must NOT be cached
  const ent = sqliteDb(ENTITY_SCHEMA);
  const idx = sqliteDb(NAME_INDEX_SCHEMA);
  ent.raw.prepare(
    "INSERT INTO extract_status(kind, file_name, file_date, source_url, sha256, loaded_at, row_count, database_bytes, load_seconds) VALUES (?,?,?,?,?,?,?,?,?)"
  ).run("entities", "SAM_PUBLIC.dat", "2026-12-01", "https://sam.gov/file", "sha-new", "2026-12-01T10:00:00Z", 1, 1024, 1);
  ent.raw.prepare(
    "INSERT INTO entities(entity_id, uei, legal_business_name, registration_status) VALUES (?,?,?,?)"
  ).run("1", "ABCDEF123456", "ACME FEDERAL SOLUTIONS LLC", "Active");
  idx.raw.prepare(
    "INSERT INTO name_index_status(kind, source_sha, source_loaded_at, row_count, synced_at) VALUES (?,?,?,?,?)"
  ).run("entities", "sha-old", "2026-11-01T10:00:00Z", 1, "2026-11-01T10:05:00Z");

  const entCacheStore = new Map<string, Response>();
  const entCache = {
    async match(req: Request) { const r = entCacheStore.get(req.url); return r ? r.clone() : undefined; },
    async put(req: Request, res: Response) { entCacheStore.set(req.url, res.clone()); },
  };
  const entEnv = {
    DB: act.db,
    ENTITY_DB: ent.db,
    NAME_INDEX_DB: idx.db,
    ANSWER_CACHE: entCache,
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  };
  const entReq = {
    jsonrpc: "2.0",
    id: 1,
    method: "tools/call",
    params: {name: "search_entities", arguments: {legal_business_name: "ACME FEDERL SOLUTIONS"}},
  };
  const entTrace1: CallTrace = {};
  const entRes1 = await handleMessage(entReq, entEnv, entTrace1) as any;
  assert.equal(entRes1.result.structuredContent.possibleMatchDegraded, true);
  assert.equal(entCacheStore.size, 0);

  // Once NAME_INDEX_DB catches up, the very next call succeeds with close matches and caches cleanly
  idx.raw.prepare("UPDATE name_index_status SET source_sha = ?, source_loaded_at = ? WHERE kind = ?")
    .run("sha-new", "2026-12-01T10:00:00Z", "entities");
  idx.raw.prepare("INSERT INTO entities_name_index(rowid, legal, dba) VALUES (?, ?, ?)")
    .run(1, "acmefederalsolutions", "");
  const entTrace2: CallTrace = {};
  const entRes2 = await handleMessage(entReq, entEnv, entTrace2) as any;
  assert.equal(entTrace2.cache, "miss");
  assert.equal(entRes2.result.structuredContent.possibleMatchDegraded, undefined);
  assert.equal(entRes2.result.structuredContent.possibleMatches.length, 1);
  assert.equal(entCacheStore.size, 1);

  // 3. String include_archived: "true" participates in archive load-stamp invalidation and telemetry
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?)").run(
    "archive_loaded_stamp",
    JSON.stringify([JSON.stringify("2026-12-15T06:25:00Z"), null]),
  );
  const archCacheStore = new Map<string, Response>();
  const archCache = {
    async match(req: Request) { const r = archCacheStore.get(req.url); return r ? r.clone() : undefined; },
    async put(req: Request, res: Response) { archCacheStore.set(req.url, res.clone()); },
  };
  const archEnv = {
    DB: act.db,
    ENTITY_DB: ent.db,
    HISTORY_DB: hist.db,
    ANSWER_CACHE: archCache,
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  };
  const archReq = {
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {name: "search_opportunities", arguments: {keywords: "zero trust", include_archived: "true"}},
  };
  const archTrace1: CallTrace = {};
  const archRes1 = await handleMessage(archReq, archEnv, archTrace1) as any;
  assert.equal(archTrace1.cache, "miss");
  assert.equal(archTrace1.scope, "archived");
  assert.equal(archTrace1.archiveYield, "both");
  assert.equal(archRes1.result.structuredContent.archived_matches, 1);

  // Same stamp -> cache hit
  const archTrace2: CallTrace = {};
  await handleMessage(archReq, archEnv, archTrace2);
  assert.equal(archTrace2.cache, "hit");
  assert.equal(archTrace2.scope, "archived");
  assert.equal(archTrace2.archiveYield, "both");

  // Bump archive_loaded_stamp only (active loaded_at unchanged) -> must invalidate cache!
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?)").run(
    "archive_loaded_stamp",
    JSON.stringify([JSON.stringify("2026-12-15T08:25:00Z"), null]),
  );
  const archTrace3: CallTrace = {};
  await handleMessage(archReq, archEnv, archTrace3);
  assert.equal(archTrace3.cache, "miss");
});

test("Round 2 P1 #3: getOpportunity with fast R2 failure never fires unhandledRejection while DB awaits", async () => {
  const act = sqliteDb(ACTIVE_SCHEMA);
  const hist = sqliteDb(HISTORY_SCHEMA);
  seedActive(act.raw);
  seedUnifiedHistory(hist.raw);

  const makeSlowDb = (inner: Database): Database => ({
    prepare(sql: string) {
      const p = inner.prepare(sql);
      return {
        bind(...values: unknown[]) {
          const b = p.bind(...values);
          return {
            async all<T = Record<string, unknown>>() {
              await new Promise(r => setTimeout(r, 25));
              return b.all<T>();
            },
          };
        },
      };
    },
  });

  const failingR2 = {
    async get() {
      throw new Error("R2 immediate transient failure");
    },
  };

  let unhandled: unknown = null;
  const onUnhandled = (reason: unknown) => { unhandled = reason; };
  process.on("unhandledRejection", onUnhandled);
  try {
    // Active-only path
    const res1 = await getOpportunity(
      makeSlowDb(act.db),
      {notice_id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
      NOW,
      undefined,
      undefined,
      failingR2,
    ) as any;
    assert.equal(res1.found, true);
    assert.ok(res1.notes.some((n: string) => /temporarily unavailable/i.test(n)));

    // Active + history path
    const res2 = await getOpportunity(
      makeSlowDb(act.db),
      {notice_id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
      NOW,
      makeSlowDb(hist.db),
      undefined,
      failingR2,
    ) as any;
    assert.equal(res2.found, true);
    assert.ok(res2.notes.some((n: string) => /temporarily unavailable/i.test(n)));
  } finally {
    process.off("unhandledRejection", onUnhandled);
  }
  assert.equal(unhandled, null);
});

test("Round 2 P1 #1: archived deadline_from/deadline_to uses arch_deadline_posted index in MCP and Explorer", async () => {
  const act = sqliteDb(ACTIVE_SCHEMA);
  const hist = sqliteDb(HISTORY_SCHEMA);
  seedActive(act.raw);
  seedUnifiedHistory(hist.raw);
  // Give the archived row a response_deadline so it matches deadline_from/deadline_to
  hist.raw.prepare("UPDATE archived_opportunities SET response_deadline = '2021-07-01T17:00:00-04:00', response_deadline_utc = '2021-07-01T21:00:00Z' WHERE notice_id = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'").run();

  const seenHistSql: string[] = [];
  const spyHist: Database = {
    retentionYears: 6,
    prepare(sql: string) {
      seenHistSql.push(sql);
      return hist.db.prepare(sql);
    },
    batch: hist.db.batch,
  };

  // 1. MCP search_opportunities with include_archived + deadline_from/deadline_to
  const mcpRes = await searchOpportunities(
    act.db,
    {include_archived: true, deadline_from: "2021-06-01", deadline_to: "2021-07-31", limit: 10},
    NOW,
    spyHist,
  );
  assert.equal(mcpRes.archived_matches, 1);
  assert.ok(seenHistSql.some(s => s.includes("INDEXED BY arch_deadline_posted")), "MCP archive deadline query must use arch_deadline_posted");

  // Verify SQLite query planner actually uses arch_deadline_posted
  const plan = hist.raw.prepare(
    "EXPLAIN QUERY PLAN SELECT o.rowid FROM archived_opportunities o INDEXED BY arch_deadline_posted WHERE o.is_latest = 1 AND substr(o.response_deadline, 1, 10) >= ? AND substr(o.response_deadline, 1, 10) <= ? ORDER BY o.posted_date DESC, o.posted_at DESC, o.notice_id ASC LIMIT 10"
  ).all("2021-06-01", "2021-07-31").map((r: any) => String(r.detail)).join(" | ");
  assert.match(plan, /USING (COVERING )?INDEX arch_deadline_posted/, plan);

  // 2. Explorer /search and /overview with scope=archived + deadline_from/deadline_to
  seenHistSql.length = 0;
  const searchUrl = new URL("https://sam.1102tools.com/api/explorer/search?scope=archived&deadline_from=2021-06-01&deadline_to=2021-07-31&limit=5");
  const searchRes = await handleExplorerApi(new Request(searchUrl), searchUrl, act.db, [spyHist], "stamp-1", "test-sha");
  assert.equal(searchRes.status, 200);
  const searchBody = await searchRes.json() as any;
  assert.equal(searchBody.archived_matches, 1);
  assert.ok(seenHistSql.some(s => s.includes("INDEXED BY arch_deadline_posted")), "Explorer search must use arch_deadline_posted");

  seenHistSql.length = 0;
  const ovUrl = new URL("https://sam.1102tools.com/api/explorer/overview?scope=archived&deadline_from=2021-06-01&deadline_to=2021-07-31");
  const ovRes = await handleExplorerApi(new Request(ovUrl), ovUrl, act.db, [spyHist], "stamp-1", "test-sha");
  assert.equal(ovRes.status, 200);
  const ovBody = await ovRes.json() as any;
  assert.equal(ovBody.totals.archived, 1);
  assert.ok(seenHistSql.some(s => s.includes("INDEXED BY arch_deadline_posted")), "Explorer overview must use arch_deadline_posted");
});

test("Round 2 P1 #2: archive_explorer_agency_rollups serves top agencies with 0 origin-host queries and falls back for unlisted agencies", async () => {
  const act = sqliteDb(ACTIVE_SCHEMA);
  const hist = sqliteDb(HISTORY_SCHEMA);
  seedActive(act.raw);
  seedUnifiedHistory(hist.raw);
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?)").run(
    "archive_history_meta",
    JSON.stringify({retention_window: "6 years rolling", archived_notices: 100, archived_latest_versions: 80}),
  );
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?)").run(
    "archive_explorer_agency_rollups",
    JSON.stringify({
      "DEPT OF DEFENSE": {
        total: 42,
        timeline: [{value: "2024-05", count: 42}],
        agency: [{value: "DEPT OF DEFENSE", count: 42}],
        notice_type: [{value: "Solicitation", count: 42}],
        set_aside: [{value: "SBA", count: 42}],
        naics: [{value: "541512", count: 42}],
      },
    }),
  );

  let histQueries = 0;
  const spyHist: Database = {
    retentionYears: 6,
    prepare(sql: string) {
      if (sql !== ARCHIVE_PROBE_SQL) histQueries++;  // the "does the archive answer" check reads one row
      return hist.db.prepare(sql);
    },
    batch(stmts) {
      histQueries++;
      return hist.db.batch!(stmts);
    },
  };

  // 1. Top agency in archive_explorer_agency_rollups -> 0 origin-host queries!
  const dodUrl = new URL("https://sam.1102tools.com/api/explorer/overview?scope=both&agency=dept+of+defense");
  const dodRes = await handleExplorerApi(new Request(dodUrl), dodUrl, act.db, [spyHist], "stamp-1", "test-sha");
  assert.equal(dodRes.status, 200);
  const dodBody = await dodRes.json() as any;
  assert.equal(dodBody.totals.archived, 42);
  assert.equal(dodBody.totals.active, 1);
  assert.equal(histQueries, 0);

  // 2. Agency NOT in top-15 rollup map -> must fall back to live archive query (never falsely return 0!)
  const vaUrl = new URL("https://sam.1102tools.com/api/explorer/overview?scope=both&agency=VETERANS+AFFAIRS");
  const vaRes = await handleExplorerApi(new Request(vaUrl), vaUrl, act.db, [spyHist], "stamp-1", "test-sha");
  assert.equal(vaRes.status, 200);
  const vaBody = await vaRes.json() as any;
  assert.equal(vaBody.totals.archived, 1);
  assert.ok(histQueries > 0);
});

test("Round 2 Graceful Origin-Down: Explorer scope=both degrades to live 200 (no-store, uncached), scope=archived/changes 503, MCP clear error", async () => {
  const act = sqliteDb(ACTIVE_SCHEMA);
  const ent = sqliteDb(ENTITY_SCHEMA);
  seedActive(act.raw);

  const downOriginDb: Database = {
    retentionYears: 6,
    prepare() {
      return {
        bind() {
          return {
            async all() {
              throw new HistoryOriginError("history_origin_http", "History origin returned HTTP 502.", 502);
            },
          };
        },
      };
    },
    async batch() {
      throw new HistoryOriginError("history_origin_http", "History origin returned HTTP 502.", 502);
    },
  };

  const cacheStore = new Map<string, Response>();
  const cache = {
    async match(req: Request) { const r = cacheStore.get(req.url); return r ? r.clone() : undefined; },
    async put(req: Request, res: Response) { cacheStore.set(req.url, res.clone()); },
  };

  // 1. Explorer /overview scope=both -> 200 live + archive_degraded + no-store + not cached
  const ovBothUrl = new URL("https://sam.1102tools.com/api/explorer/overview?scope=both&agency=DEPT+OF+DEFENSE");
  const ovBothRes = await handleExplorerApi(new Request(ovBothUrl), ovBothUrl, act.db, [downOriginDb], "stamp-1", "test-sha", cache);
  assert.equal(ovBothRes.status, 200);
  assert.equal(ovBothRes.headers.get("Cache-Control"), "no-store");
  const ovBoth = await ovBothRes.json() as any;
  assert.equal(ovBoth.archive_degraded, true);
  assert.equal(ovBoth.archive_degraded_reason, "6-year historical archive is temporarily unavailable. Showing live SAM.gov notices only.");
  assert.equal(ovBoth.totals.active, 1);
  assert.equal(ovBoth.totals.archived, 0);
  assert.equal(cacheStore.size, 0);

  // 1b. Explorer /overview scope=active (no archive_history_meta in D1) -> 200 live + archive_degraded + no-store + not cached
  const ovActUrl = new URL("https://sam.1102tools.com/api/explorer/overview?scope=active");
  const ovActRes = await handleExplorerApi(new Request(ovActUrl), ovActUrl, act.db, [downOriginDb], "stamp-1", "test-sha", cache);
  assert.equal(ovActRes.status, 200);
  assert.equal(ovActRes.headers.get("Cache-Control"), "no-store");
  const ovAct = await ovActRes.json() as any;
  assert.equal(ovAct.archive_degraded, true);
  assert.equal(ovAct.archive_degraded_reason, "6-year historical archive is temporarily unavailable. Showing live SAM.gov notices only.");
  assert.equal(ovAct.totals.active, 1);
  assert.equal(ovAct.totals.archived, 0);
  assert.equal(cacheStore.size, 0);

  // 2. Explorer /search scope=both -> 200 live + archive_degraded + no-store + not cached
  const sBothUrl = new URL("https://sam.1102tools.com/api/explorer/search?scope=both&keywords=zero+trust");
  const sBothRes = await handleExplorerApi(new Request(sBothUrl), sBothUrl, act.db, [downOriginDb], "stamp-1", "test-sha", cache);
  assert.equal(sBothRes.status, 200);
  assert.equal(sBothRes.headers.get("Cache-Control"), "no-store");
  const sBoth = await sBothRes.json() as any;
  assert.equal(sBoth.archive_degraded, true);
  assert.equal(sBoth.active_matches, 1);
  assert.equal(sBoth.archived_matches, 0);
  assert.equal(sBoth.opportunities.length, 1);
  assert.equal(cacheStore.size, 0);

  // 3. Explorer /export.csv and /export.md scope=both -> 200 live + X-1102tools-Archive-Degraded: true + no-store + exposed header
  for (const ep of ["export.csv", "export.md"]) {
    const expUrl = new URL(`https://sam.1102tools.com/api/explorer/${ep}?scope=both&keywords=zero+trust`);
    const expRes = await handleExplorerApi(new Request(expUrl), expUrl, act.db, [downOriginDb], "stamp-1", "test-sha", cache);
    assert.equal(expRes.status, 200);
    assert.equal(expRes.headers.get("Cache-Control"), "no-store");
    assert.equal(expRes.headers.get("X-1102tools-Archive-Degraded"), "true");
    assert.ok((expRes.headers.get("Access-Control-Expose-Headers") ?? "").includes("X-1102tools-Archive-Degraded"));
    const body = await expRes.text();
    assert.ok(body.includes("Active Zero Trust Modernization"));
    assert.equal(cacheStore.size, 0);
  }

  // 4. Explorer scope=archived (/overview, /search) and /changes -> 503 with archive_degraded: true + no-store
  for (const path of ["/api/explorer/overview?scope=archived", "/api/explorer/search?scope=archived", "/api/explorer/changes"]) {
    const u = new URL(`https://sam.1102tools.com${path}`);
    const r = await handleExplorerApi(new Request(u), u, act.db, [downOriginDb], "stamp-1", "test-sha", cache);
    assert.equal(r.status, 503, path);
    assert.equal(r.headers.get("Cache-Control"), "no-store", path);
    const body = await r.json() as any;
    assert.equal(body.archive_degraded, true, path);
    assert.equal(body.error, "SAM.gov 6-year historical archive is temporarily unavailable. Live active notices are still available.");
  }

  // 5. MCP handleMessage catching HistoryOriginError -> clear tool error pointing to live notices
  const mcpEnv = {
    DB: act.db,
    ENTITY_DB: ent.db,
    HISTORY_DB: downOriginDb,
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  };
  const mcpRes = await handleMessage(
    {jsonrpc: "2.0", id: 9, method: "tools/call", params: {name: "search_opportunities", arguments: {keywords: "zero trust", include_archived: true}}},
    mcpEnv,
  ) as any;
  assert.equal(mcpRes.result.isError, true);
  assert.equal(
    mcpRes.result.structuredContent.error,
    "SAM.gov 6-year historical archive is temporarily unavailable. Live active notices are still searchable (omit include_archived or set include_archived to false).",
  );
});

test("Round 3 P1: arch_deadline_posted covers COUNT+nr/facets and arch_rid_facets covers FTS5 + deadline", async () => {
  const act = sqliteDb(ACTIVE_SCHEMA);
  const hist = sqliteDb(HISTORY_SCHEMA);
  seedActive(act.raw);
  seedUnifiedHistory(hist.raw);
  hist.raw.prepare("UPDATE archived_opportunities SET response_deadline = '2021-07-01T17:00:00-04:00', response_deadline_utc = '2021-07-01T21:00:00Z' WHERE notice_id = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'").run();

  const seenHistSql: string[] = [];
  const spyHist: Database = {
    retentionYears: 6,
    prepare(sql: string) {
      seenHistSql.push(sql);
      return hist.db.prepare(sql);
    },
    batch: hist.db.batch,
  };

  // 1. MCP search_opportunities (sort="deadline" + deadline_from/to): COUNT+nr AND row scan are COVERING INDEX arch_deadline_posted
  const mcpDl = await searchOpportunities(
    act.db,
    {include_archived: true, sort: "deadline", deadline_from: "2021-06-01", deadline_to: "2021-07-31", limit: 3},
    NOW,
    spyHist,
  );
  assert.equal(mcpDl.archived_matches, 1);
  const countPlan = hist.raw.prepare(
    "EXPLAIN QUERY PLAN SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN o.notice_type IN ('Award Notice', 'Justification', 'Justification and Approval (J&A)') THEN 1 ELSE 0 END), 0) AS nr FROM archived_opportunities o INDEXED BY arch_deadline_posted WHERE o.is_latest = 1 AND substr(o.response_deadline, 1, 10) >= ? AND substr(o.response_deadline, 1, 10) <= ?"
  ).all("2021-06-01", "2021-07-31").map((r: any) => String(r.detail)).join(" | ");
  assert.match(countPlan, /USING COVERING INDEX arch_deadline_posted/, countPlan);

  const rowPlan = hist.raw.prepare(
    "EXPLAIN QUERY PLAN SELECT o.rowid AS _rid FROM archived_opportunities o INDEXED BY arch_deadline_posted WHERE o.is_latest = 1 AND substr(o.response_deadline, 1, 10) >= ? AND substr(o.response_deadline, 1, 10) <= ? ORDER BY o.posted_date DESC, o.posted_at DESC, o.notice_id ASC LIMIT 3"
  ).all("2021-06-01", "2021-07-31").map((r: any) => String(r.detail)).join(" | ");
  assert.match(rowPlan, /USING COVERING INDEX arch_deadline_posted/, rowPlan);

  // 2. FTS5 (keywords) + deadline_from/to uses COVERING INDEX arch_rid_facets in BOTH MCP and Explorer
  seenHistSql.length = 0;
  const mcpFtsDl = await searchOpportunities(
    act.db,
    {include_archived: true, keywords: "zero trust", deadline_from: "2021-06-01", deadline_to: "2021-07-31", limit: 3},
    NOW,
    spyHist,
  );
  assert.equal(mcpFtsDl.archived_matches, 1);
  assert.ok(seenHistSql.some(s => s.includes("INDEXED BY arch_rid_facets")), "MCP FTS+deadline must use arch_rid_facets");

  const ftsPlan = hist.raw.prepare(
    "EXPLAIN QUERY PLAN SELECT o.rowid FROM archived_opportunities_fts JOIN archived_opportunities o INDEXED BY arch_rid_facets ON o.rowid = archived_opportunities_fts.rowid WHERE archived_opportunities_fts MATCH ? AND o.is_latest = 1 AND substr(o.response_deadline, 1, 10) >= ? AND substr(o.response_deadline, 1, 10) <= ?"
  ).all('"zero" "trust"', "2021-06-01", "2021-07-31").map((r: any) => String(r.detail)).join(" | ");
  assert.match(ftsPlan, /USING COVERING INDEX arch_rid_facets/, ftsPlan);

  seenHistSql.length = 0;
  const expFtsUrl = new URL("https://sam.1102tools.com/api/explorer/search?scope=archived&keywords=zero+trust&deadline_from=2021-06-01&deadline_to=2021-07-31&limit=5");
  const expFtsRes = await handleExplorerApi(new Request(expFtsUrl), expFtsUrl, act.db, [spyHist], "stamp-1", "test-sha");
  assert.equal(expFtsRes.status, 200);
  const expFtsBody = await expFtsRes.json() as any;
  assert.equal(expFtsBody.archived_matches, 1);
  assert.ok(seenHistSql.some(s => s.includes("INDEXED BY arch_rid_facets")), "Explorer FTS+deadline must use arch_rid_facets");
});

test("an archive search waits in line while every search slot is taken, and only then", async () => {
  const client = (answers: (() => Response)[], busyWaitMs?: number) => {
    let calls = 0;
    const db = createRemoteHistoryDb("https://o.example", "s", {busyWaitMs, fetchImpl: (async () => answers[Math.min(calls++, answers.length - 1)]()) as typeof fetch});
    return {ask: () => db.prepare("SELECT 1").bind().all(), calls: () => calls};
  };
  const busy = () => Response.json({error: "Origin busy; try again shortly."}, {status: 503});
  const ok = () => Response.json({results: [{n: 1}]});
  const burst = client([busy, busy, ok], 10_000);
  assert.deepEqual(await burst.ask(), {results: [{n: 1}]});
  assert.equal(burst.calls(), 3);
  // Still busy when the wait is spent: the busy answer goes out as before.
  const nonstop = client([busy], 1_200);
  await assert.rejects(nonstop.ask, (e: unknown) => e instanceof HistoryOriginError && e.status === 503);
  assert.ok(nonstop.calls() >= 2);
  // A client with a backup to turn to does not wait, and no other failure is asked twice.
  for (const [answer, wait] of [[busy, undefined], [() => Response.json({error: "Database unavailable: OperationalError"}, {status: 503}), 10_000], [() => new Response("", {status: 504}), 10_000]] as const) {
    const once = client([answer], wait);
    await assert.rejects(once.ask);
    assert.equal(once.calls(), 1);
  }
});
