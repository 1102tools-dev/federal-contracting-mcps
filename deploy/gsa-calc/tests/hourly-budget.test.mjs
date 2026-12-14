import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { HourlyBudget, budgetMessage, readBoundedBody, BodyTimeoutError, toolBudgetCost } from '../src/hourly-budget.ts';

function storage(db) {
  return {
    sql: { exec(query, ...params) {
      const statement=db.prepare(query);
      const rows=query.startsWith('SELECT') ? statement.all(...params) : (statement.run(...params), []);
      return {one() { assert.equal(rows.length,1); return rows[0]; }};
    }},
    transactionSync(fn) {db.exec('BEGIN IMMEDIATE');try {const out=fn();db.exec('COMMIT');return out;} catch(error){db.exec('ROLLBACK');throw error;}}
  };
}

test('500 reservations persist across recreated objects and expire on a rolling hour',()=>{
  const db=new DatabaseSync(':memory:');const store=storage(db);
  for(let i=0;i<500;i++) assert.equal(new HourlyBudget(store).reserve(1_000_000+i*600).allowed,true);
  assert.deepEqual(new HourlyBudget(store).reserve(1_300_000),{allowed:false,remaining:0,retryAfter:3300,reason:"hourly"});
  assert.deepEqual(new HourlyBudget(store).reserve(4_600_000),{allowed:true,remaining:0,retryAfter:0,reason:"allowed"});
  assert.equal(db.prepare('SELECT COUNT(*) AS count FROM calc_hourly_attempts_v1').get().count,500);
  db.close();
});

test('parallel callers cannot reserve more than the shared budget',async()=>{
  const db=new DatabaseSync(':memory:');const store=storage(db);
  const results=await Promise.all(Array.from({length:510},async()=>new HourlyBudget(store).reserve(1_000_000)));
  assert.equal(results.filter(r=>r.allowed).length,500);db.close();
});

test('storage failure fails closed',()=>{
  const db=new DatabaseSync(':memory:');const b=new HourlyBudget(storage(db));db.close();
  assert.throws(()=>b.reserve(1_000_000));
});

test('bounded body accepts limit and rejects oversized streaming bodies',async()=>{
  for(const size of [0,65536,65537]) {
    const request=new Request('https://example.test/mcp',{method:'POST',body:new Uint8Array(size)});
    const result=await readBoundedBody(request);
    if(size>65536) assert.equal(result,null);else assert.equal(result.byteLength,size);
  }
});

test('slow request body times out and cancels the stream',async()=>{
  let cancelled=false;
  const stream=new ReadableStream({cancel(){cancelled=true;}});
  const request=new Request('https://example.test/mcp',{method:'POST',body:stream,duplex:'half'});
  await assert.rejects(readBoundedBody(request,10),BodyTimeoutError);
  assert.equal(cancelled,true);
});

test('provider cooldown survives recreation and cannot be shortened',()=>{
  const db=new DatabaseSync(':memory:');const store=storage(db);const first=new HourlyBudget(store);
  first.observeCooldown(2221,1_000_000);first.observeCooldown(10,1_000_000);
  assert.deepEqual(new HourlyBudget(store).reserve(1_300_000),{allowed:false,remaining:500,retryAfter:1921,reason:'provider'});
  assert.equal(new HourlyBudget(store).reserve(3_221_000).allowed,true);
  db.close();
});

test('turned-away tool calls read plainly, in minutes',()=>{
  assert.equal(budgetMessage({reason:'hourly',retryAfter:3300}),'The hosted GSA CALC+ server has used its shared hourly budget of 500 calls. Try again in about 55 minutes. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted');
  assert.equal(budgetMessage({reason:'hourly',retryAfter:1}),'The hosted GSA CALC+ server has used its shared hourly budget of 500 calls. Try again in about 1 minute. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted');
  assert.equal(budgetMessage({reason:'provider',retryAfter:1921}),"The government's GSA CALC+ API is limiting requests right now. This is on the government's side. Try again in about 33 minutes.");
  assert.equal(budgetMessage({reason:'provider',retryAfter:61}),"The government's GSA CALC+ API is limiting requests right now. This is on the government's side. Try again in about 2 minutes.");
});

test('vendor_rate_card reserves 2 slots and denies cleanly when only 1 slot remains',()=>{
  assert.equal(toolBudgetCost('vendor_rate_card'),2);
  assert.equal(toolBudgetCost('keyword_search'),1);
  assert.equal(toolBudgetCost(undefined),1);
  const db=new DatabaseSync(':memory:');const store=storage(db);const budget=new HourlyBudget(store);
  for(let i=0;i<499;i++) assert.equal(budget.reserve(1_000_000+i*600,1).allowed,true);
  // 1 slot left: a 2-slot vendor_rate_card call is denied without consuming the last slot.
  const denied=budget.reserve(1_300_000,2);
  assert.equal(denied.allowed,false);
  assert.equal(denied.remaining,1);
  assert.equal(denied.reason,'hourly');
  assert.equal(denied.retryAfter,3300);
  // A 1-slot tool can still use the remaining slot.
  assert.deepEqual(budget.reserve(1_300_000,1),{allowed:true,remaining:0,retryAfter:0,reason:'allowed'});
  // Once 2 oldest attempts expire (1_000_000 and 1_000_600), a 2-slot reservation succeeds.
  assert.deepEqual(budget.reserve(4_600_600,2),{allowed:true,remaining:0,retryAfter:0,reason:'allowed'});
  assert.equal(db.prepare('SELECT COUNT(*) AS count FROM calc_hourly_attempts_v1').get().count,500);
  db.close();
});
