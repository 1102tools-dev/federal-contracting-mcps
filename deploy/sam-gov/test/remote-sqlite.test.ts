import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import test from "node:test";
import worker, {failureCategory, resolveHistoryDbs} from "../src/index.ts";
import {createRemoteHistoryDb, HistoryOriginError} from "../src/remote-sqlite.ts";
import {getDataStatus, getOpportunity, searchOpportunities, summarizeOpportunities, type Database} from "../src/tools.ts";

const ACTIVE_SCHEMA = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");
const HISTORY_SCHEMA = readFileSync(new URL("../history-schema.sql", import.meta.url), "utf8");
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
