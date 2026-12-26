import assert from "node:assert/strict";
import {beforeEach, test} from "node:test";
import {attachmentsBucket, boxHealth, createBoxFirstDb, noticesDb, noticesOriginEnabled, type BoxFirstTrace} from "../src/box-first.ts";
import {HistoryOriginError} from "../src/remote-sqlite.ts";
import type {Database} from "../src/public-types.ts";

const env = (fetchImpl: typeof fetch) => ({NOTICES_ORIGIN: "on", HISTORY_ORIGIN_URL: "https://origin.test/", ORIGIN_SECRET: "s", NOTICES_ORIGIN_FETCH: fetchImpl});
const newTrace = (): BoxFirstTrace => ({origin: 0, backup: 0});
function fakeDb(name: string, fail?: () => Error) {
  const asked: string[] = [];
  const answer = (sql: string) => {asked.push(sql); if (fail) throw fail(); return {results: [{from: name, sql}] as any[]};};
  const db: Database = {
    prepare: sql => ({bind: () => ({sql, all: async () => answer(sql)}) as any}),
    batch: async stmts => stmts.map(s => answer((s as any).sql)),
  };
  return {db, asked};
}
beforeEach(() => {boxHealth.downUntil = 0;});

test("the origin server answers, and Cloudflare is not asked", async () => {
  const box = fakeDb("box"), d1 = fakeDb("d1"), trace = newTrace();
  const db = createBoxFirstDb(box.db, d1.db, trace);
  assert.equal((await db.prepare("A").bind().all<any>()).results[0].from, "box");
  assert.deepEqual((await db.batch!([db.prepare("B").bind(), db.prepare("C").bind()])).map(r => r.results[0].from), ["box", "box"]);
  assert.deepEqual([d1.asked, trace], [[], {origin: 2, backup: 0}]);
});

test("origin off: Cloudflare answers, and later queries skip the origin until the retry time", async () => {
  const box = fakeDb("box", () => new HistoryOriginError("history_origin_http", "x", 530)), d1 = fakeDb("d1"), trace = newTrace();
  const db = createBoxFirstDb(box.db, d1.db, trace);
  assert.equal((await db.prepare("A").bind().all<any>()).results[0].from, "d1");
  assert.deepEqual((await db.batch!([db.prepare("B").bind(), db.prepare("C").bind()])).map(r => r.results[0].from), ["d1", "d1"]);
  assert.deepEqual(box.asked, ["A"]);
  assert.deepEqual([trace.backup, trace.failure], [2, "notices_origin_http"]);
  boxHealth.downUntil = Date.now() - 1;
  await db.prepare("D").bind().all();
  assert.deepEqual(box.asked, ["A", "D"]);
});

test("a busy or refusing origin is asked again for the next query", async () => {
  for (const status of [503, 400]) {
    const box = fakeDb("box", () => new HistoryOriginError("history_origin_http", "x", status)), d1 = fakeDb("d1");
    const db = createBoxFirstDb(box.db, d1.db, newTrace());
    await db.prepare("A").bind().all();
    await db.prepare("B").bind().all();
    assert.deepEqual([box.asked, d1.asked], [["A", "B"], ["A", "B"]]);
  }
});

test("both sides failing gives Cloudflare's error", async () => {
  const db = createBoxFirstDb(fakeDb("box", () => new HistoryOriginError("history_origin", "off")).db, fakeDb("d1", () => new Error("D1_ERROR")).db, newTrace());
  await assert.rejects(db.prepare("A").bind().all(), /D1_ERROR/);
});

test("noticesDb asks /notices/query with the secret; switched off it is D1 itself", async () => {
  const seen: string[] = [];
  const e = env(async (url, init) => {
    seen.push(`${url} ${(init!.headers as any)["X-Origin-Auth"]} ${init!.body}`);
    return Response.json({results: [{n: 1}]});
  });
  const d1 = fakeDb("d1");
  assert.deepEqual((await noticesDb(e, d1.db, newTrace()).prepare("SELECT ?").bind(7).all()).results, [{n: 1}]);
  assert.deepEqual(seen, ['https://origin.test/notices/query s {"sql":"SELECT ?","params":[7]}']);
  assert.equal(noticesDb({...e, NOTICES_ORIGIN: undefined}, d1.db, newTrace()), d1.db);
  assert.equal(noticesOriginEnabled({...e, ORIGIN_SECRET: ""}), false);
});

test("attachments: origin first, 404 means none, R2 only when the origin cannot answer", async () => {
  let status = 200, r2 = 0;
  const bucket = {get: async () => {r2++; return {body: new Response("from r2").body};}};
  const trace = newTrace();
  const b = attachmentsBucket(env(async url => {
    assert.equal(url, "https://origin.test/attachments/notices/ab.json.gz");
    return new Response(status === 200 ? "from box" : "no", {status});
  }), bucket, trace)!;
  assert.equal(await new Response((await b.get("notices/ab.json.gz"))!.body).text(), "from box");
  status = 404;
  assert.equal(await b.get("notices/ab.json.gz"), null);
  assert.equal(r2, 0);
  status = 503;
  assert.equal(await new Response((await b.get("notices/ab.json.gz"))!.body).text(), "from r2");
  assert.deepEqual([r2, trace.origin, trace.backup], [1, 2, 1]);
});
