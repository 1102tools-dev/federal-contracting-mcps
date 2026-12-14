import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { HourlyBudget, budgetMessage, toolBudgetCost } from '../src/hourly-budget.ts';
import { withEdgeCache } from '../../shared/edge.ts';

function storage(db) {
  return {
    sql: {
      exec(query, ...params) {
        const statement = db.prepare(query);
        const rows = query.startsWith('SELECT') ? statement.all(...params) : (statement.run(...params), []);
        return { one() { assert.equal(rows.length, 1); return rows[0]; } };
      },
    },
    transactionSync(fn) {
      db.exec('BEGIN IMMEDIATE');
      try {
        const out = fn();
        db.exec('COMMIT');
        return out;
      } catch (error) {
        db.exec('ROLLBACK');
        throw error;
      }
    },
  };
}

test('CALC-2: withEdgeCache isolates 2026-07-28 and handshake protocol responses for gsa-calc', async () => {
  const store = new Map();
  const cache = {
    async match(req) { return store.get(req.url)?.clone(); },
    async put(req, res) { store.set(req.url, res.clone()); },
  };
  const body = new TextEncoder().encode(JSON.stringify({
    jsonrpc: '2.0',
    id: 1,
    method: 'tools/call',
    params: { name: 'keyword_search', arguments: { keyword: 'Engineer' } },
  })).buffer;

  const handshakeReq = new Request('https://gsa-calc.1102tools.com/mcp', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'MCP-Protocol-Version': '2025-11-25' },
  });
  const modernReq = new Request('https://gsa-calc.1102tools.com/mcp', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Accept': 'application/json',
      'MCP-Protocol-Version': '2026-07-28',
      'mcp-method': 'tools/call',
      'mcp-name': 'keyword_search',
    },
  });

  const h1 = await withEdgeCache(body, { service: 'gsa-calc', ttl: 43200, release: 'sha1', request: handshakeReq, cache }, async () =>
    Response.json({ jsonrpc: '2.0', id: 1, result: { content: [{ type: 'text', text: 'handshake' }] } }),
  );
  assert.equal(h1.headers.get('X-1102tools-Cache'), 'miss');

  const m1 = await withEdgeCache(body, { service: 'gsa-calc', ttl: 43200, release: 'sha1', request: modernReq, cache }, async () =>
    Response.json({ jsonrpc: '2.0', id: 1, result: { resultType: 'complete', content: [{ type: 'text', text: 'modern' }] } }),
  );
  assert.equal(m1.headers.get('X-1102tools-Cache'), 'miss');

  const h2 = await withEdgeCache(body, { service: 'gsa-calc', ttl: 43200, release: 'sha1', request: handshakeReq, cache }, async () => {
    throw new Error('should hit handshake cache');
  });
  assert.equal(h2.headers.get('X-1102tools-Cache'), 'hit');
  const h2Json = await h2.json();
  assert.equal(h2Json.result.resultType, undefined);
  assert.equal(h2Json.result.content[0].text, 'handshake');

  const m2 = await withEdgeCache(body, { service: 'gsa-calc', ttl: 43200, release: 'sha1', request: modernReq, cache }, async () => {
    throw new Error('should hit modern cache');
  });
  assert.equal(m2.headers.get('X-1102tools-Cache'), 'hit');
  const m2Json = await m2.json();
  assert.equal(m2Json.result.resultType, 'complete');
  assert.equal(m2Json.result.content[0].text, 'modern');
});

test('CALC-3: Worker-layer HourlyBudget & cooldown coordination applies across Origin and Container fallback', async () => {
  const db = new DatabaseSync(':memory:');
  const budget = new HourlyBudget(storage(db));
  const reserved = new Map();
  let now = 1_700_000_000_000;

  // Simulate the GSACalc DO internal /__budget/reserve and /__budget/cooldown handlers + Worker dispatch.
  function doReserve(toolName, budgetKey) {
    if (budgetKey && reserved.has(budgetKey)) {
      return { allowed: true, remaining: reserved.get(budgetKey), retryAfter: 0, reason: 'allowed' };
    }
    const res = budget.reserve(now, toolBudgetCost(toolName));
    if (res.allowed && budgetKey) reserved.set(budgetKey, res.remaining);
    return res;
  }

  // 1. Origin call reserves a slot and returns X-1102tools-Provider-Retry-After: 120.
  const r1 = doReserve('keyword_search', 'req-1');
  assert.equal(r1.allowed, true);
  assert.equal(r1.remaining, 499);
  budget.observeCooldown(120, now);

  // 2. Subsequent call (whether destined for Origin or Container) is immediately blocked by provider cooldown.
  const r2 = doReserve('keyword_search', 'req-2');
  assert.equal(r2.allowed, false);
  assert.equal(r2.reason, 'provider');
  assert.equal(r2.retryAfter, 120);
  assert.match(budgetMessage(r2), /Try again in about 2 minutes/);

  // 3. Fallback to container with the same budgetKey does not double-count.
  now += 121_000;
  const r3 = doReserve('vendor_rate_card', 'req-3');
  assert.equal(r3.allowed, true);
  assert.equal(r3.remaining, 497);
  const r3Fallback = doReserve('vendor_rate_card', 'req-3');
  assert.equal(r3Fallback.allowed, true);
  assert.equal(r3Fallback.remaining, 497);
  db.close();
});
