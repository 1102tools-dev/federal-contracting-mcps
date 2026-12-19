import assert from "node:assert/strict";
import {test} from "node:test";
import {readFileSync} from "node:fs";
import worker, {dispatchLoads, workflowsForCron, WORKFLOWS} from "../src/index.ts";

const CDT_1010 = new Date("2026-07-15T10:10:00Z");
const CST_1445 = new Date("2026-01-15T14:45:00Z");

const cases: {cron: string; workflow: string; body: string; now: Date}[] = [
  {cron: "15 */2 * * *", workflow: "sam-opportunities-load.yml", body: '{"ref":"main"}', now: CDT_1010},
  {cron: "15 */4 * * *", workflow: "sam-public-load.yml", body: '{"ref":"main"}', now: CDT_1010},
  {cron: "45 12-17 * * *", workflow: "sam-public-load.yml", body: '{"ref":"main"}', now: CST_1445},
  {cron: "7,37 * * * *", workflow: "hosted-health.yml", body: '{"ref":"main"}', now: CDT_1010},
];
const token = "test-only-secret-never-log";
const empty = () => Response.json({total_count: 0});

for (const {cron, workflow, body, now} of cases) {
  test(`${cron} dispatches ${workflow} on main with required headers`, async () => {
    const calls: {url: string; init: RequestInit | undefined}[] = [];
    const logs: unknown[] = [];
    await dispatchLoads(cron, token, (async (url, init) => {
      calls.push({url: String(url), init});
      return init?.method === "POST" ? new Response(null, {status: 204}) : empty();
    }) as typeof fetch, entry => logs.push(entry), now);
    assert.equal(calls.length, 6);
    const post = calls.at(-1)!;
    assert.equal(post.url, `https://api.github.com/repos/1102tools-dev/federal-contracting-mcps/actions/workflows/${workflow}/dispatches`);
    assert.equal(post.init?.body, body);
    const headers = new Headers(post.init?.headers);
    assert.equal(headers.get("Authorization"), `Bearer ${token}`);
    assert.equal(headers.get("User-Agent"), "1102tools-scheduler");
    assert.equal(headers.get("Content-Type"), "application/json");
    assert.deepEqual(logs.at(-1), {workflow, status: 204});
    assert.ok(!JSON.stringify(logs).includes(token));
  });
}

test("exclusions are checked hourly while SAM posts them (12:45-17:45 UTC), whatever the season", () => {
  for (const now of [new Date("2026-07-15T12:45:00Z"), new Date("2026-01-15T17:45:00Z")]) {
    assert.deepEqual(workflowsForCron("45 12-17 * * *", now), ["sam-public-load.yml"]);
  }
  assert.deepEqual(workflowsForCron("10 10 * * *"), []);
  assert.deepEqual(workflowsForCron("10 11 * * *"), []);
});

test("wrangler crons are exactly the dispatch table", () => {
  const config = readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8");
  const crons = JSON.parse(config.replace(/^\s*\/\/.*$/gm, "")).env.production.triggers.crons as string[];
  assert.deepEqual([...crons].sort(), Object.keys(WORKFLOWS).sort());
});

for (const active of ["queued", "in_progress", "requested", "waiting", "pending"]) {
  test(`does not dispatch when ${active} exists`, async () => {
    let posts = 0;
    await dispatchLoads("15 */2 * * *", token, (async (url, init) => {
      if (init?.method === "POST") posts++;
      return Response.json({total_count: new URL(String(url)).searchParams.get("status") === active ? 1 : 0});
    }) as typeof fetch, () => {});
    assert.equal(posts, 0);
  });
}

for (const response of [() => new Response(token, {status: 401}), () => new Response(token, {status: 403}),
  () => new Response(token, {status: 502}), () => Response.json({}),
  () => Response.json({total_count: -1}), () => Response.json({total_count: 0.5}),
  () => Response.json({total_count: "0"}), () => new Response(token)]) {
  test("failed or malformed status check fails closed, throws, and never leaks secrets", async () => {
    let calls = 0;
    const logs: unknown[] = [];
    await assert.rejects(
      dispatchLoads("15 */2 * * *", token, (async () => {calls++; return response();}) as typeof fetch, entry => logs.push(entry)),
      err => {
        assert.ok(err instanceof Error);
        assert.ok(!err.message.includes(token));
        return true;
      },
    );
    assert.equal(calls, 1);
    assert.ok(!JSON.stringify(logs).includes(token));
    assert.ok(logs.every(entry => Object.keys(entry as object).sort().join() === "status,workflow"));
  });
}

test("failed POST logs HTTP status, throws, and never leaks response body", async () => {
  const logs: unknown[] = [];
  await assert.rejects(
    dispatchLoads("15 */2 * * *", token, (async (_url, init) =>
      init?.method === "POST" ? new Response(token, {status: 500}) : empty()) as typeof fetch, entry => logs.push(entry)),
    err => err instanceof Error && err.message.includes("HTTP 500") && !err.message.includes(token),
  );
  assert.deepEqual(logs.at(-1), {workflow: "sam-opportunities-load.yml", status: 500});
  assert.ok(!JSON.stringify(logs).includes(token));
});

test("transport failure redacts exception text and throws", async () => {
  const logs: unknown[] = [];
  await assert.rejects(
    dispatchLoads("15 */2 * * *", token, (async () => {throw new Error(token);}) as typeof fetch, entry => logs.push(entry)),
    err => err instanceof Error && !err.message.includes(token),
  );
  assert.deepEqual(logs, [{workflow: "sam-opportunities-load.yml", status: 0}]);
});

test("missing secret never makes a request and throws", async () => {
  await assert.rejects(
    dispatchLoads("15 */2 * * *", undefined, (async () => {assert.fail("request");}) as typeof fetch, () => {}),
    /missing GITHUB_DISPATCH_TOKEN/,
  );
});

test("unknown cron has no dispatch and Worker has no fetch handler", () => {
  assert.deepEqual(workflowsForCron("* * * * *"), []);
  assert.equal("fetch" in worker, false);
});

test("scheduled handler registers work with waitUntil", async () => {
  let promise: Promise<unknown> | undefined;
  worker.scheduled({cron: "unknown", scheduledTime: CDT_1010.getTime()} as ScheduledController, {}, {
    waitUntil(value: Promise<unknown>) {promise = value;},
  } as ExecutionContext);
  assert.ok(promise instanceof Promise);
  await promise;
});
