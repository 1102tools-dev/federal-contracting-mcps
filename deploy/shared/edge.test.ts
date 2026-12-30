// Run: node --test deploy/shared/edge.test.ts
import assert from "node:assert/strict";
import {test} from "node:test";
import {readFileSync} from "node:fs";
import {FailoverBudget, MinuteCounter, PacedCounter, RateCounter, WAIT_HEADER} from "./rate-counter.ts";
import {originFront} from "./origin-front.ts";
import {WALL_HEADER, UPSTREAM_STATUS_HEADER, ORIGIN_FAILURE_HEADER, upstreamBlocked, upstreamStatus, exactCount, logTurnedAway, callResult, mistakeIn, SETTING_NAMES, clientApp, programName, fetchWithRetry, isContainerFailure, isOriginFailure, listenAtEdge, logToolCall, explainUnavailable, TURNED_AWAY_HEADER, type CounterNamespace, originFirst, resetOriginProbes, isAiPlatform, toolName, withEdgeCache, withToolCallLog, withinLimit, withinLocalLimit, withinExactLimit, withinOriginLimit, originLimited, rateLimited, explainCapacity, isAiPlatformLive, resetLiveRanges, OPENAI_RANGES_URL, metaKeys, chatgptUser, readBounded, MAX_BODY_BYTES, MAX_RESULT_BYTES, isAuthenticatedMonitor, markOwnCall, sanitizeForwardHeaders, REQUEST_ID_HEADER, FALLBACK_EDGE_TTL, FRESHNESS_EDGE_TTL, HANDSHAKE_TTL_MS, originReleaseFit, DATA_VERSION_HEADER, resetDataVersions, type EdgeAnswerCache, FAILOVER_BLOCK_SECONDS, FAILOVER_COOLDOWN_SECONDS, FAILOVER_MAX_COOLDOWN_SECONDS, failoverFetch, failoverPace, failoverRefused, failoverTurn, noteFailoverPushback, resetFailover} from "./edge.ts";

// Tests never reach openai.com: the live AI-platform list download fails unless a test mocks it.
const networkFetch = globalThis.fetch;
globalThis.fetch = (async (input: any, init?: any) => String(input?.url ?? input) === OPENAI_RANGES_URL
  ? new Response("offline in tests", {status: 503}) : networkFetch(input, init)) as typeof fetch;

const HEADERS = {
  "content-type": "application/json",
  "accept": "application/json, text/event-stream",
  "mcp-protocol-version": "2026-07-28",
  "mcp-method": "subscriptions/listen",
};
const META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}};
const FAST = {pingMs: 5, maxMs: 12};

function listenBody(notifications: unknown, extra: Record<string, unknown> = {}): ArrayBuffer {
  const message = {jsonrpc: "2.0", id: "abc", method: "subscriptions/listen", params: {notifications, _meta: META}, ...extra};
  return new TextEncoder().encode(JSON.stringify(message)).buffer as ArrayBuffer;
}

test("serves a listen stream with the SDK's acknowledgement, pings and graceful end", async () => {
  const notifications = {toolsListChanged: true, promptsListChanged: true, resourcesListChanged: true, resourceSubscriptions: ["x://y"]};
  const response = listenAtEdge(new Headers(HEADERS), listenBody(notifications), FAST);
  assert.ok(response);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-type"), "text/event-stream");
  // Captured from the deployed bls-oews container for the same request.
  const ack = 'event: message\r\ndata: {"jsonrpc":"2.0","method":"notifications/subscriptions/acknowledged","params":{"_meta":{"io.modelcontextprotocol/subscriptionId":"abc"},"notifications":{"toolsListChanged":true,"promptsListChanged":true,"resourcesListChanged":true,"resourceSubscriptions":["x://y"]}}}\r\n\r\n';
  const end = 'event: message\r\ndata: {"jsonrpc":"2.0","id":"abc","result":{"_meta":{"io.modelcontextprotocol/subscriptionId":"abc"},"resultType":"complete"}}\r\n\r\n';
  assert.equal(await response.text(), ack + ": ping\r\n\r\n".repeat(2) + end);
});

test("acknowledges only true flags and non-empty URI lists, like the SDK", async () => {
  const response = listenAtEdge(new Headers(HEADERS), listenBody({toolsListChanged: false, promptsListChanged: null, resourceSubscriptions: []}), FAST);
  assert.ok(response);
  assert.match(await response.text(), /"notifications":\{\}\}\}/);
});

test("stops writing when the client disconnects", async () => {
  const response = listenAtEdge(new Headers(HEADERS), listenBody({toolsListChanged: true}), {pingMs: 5, maxMs: 60_000});
  assert.ok(response?.body);
  const reader = response.body.getReader();
  await reader.read();
  await reader.cancel();
  await new Promise(resolve => setTimeout(resolve, 20));
});

test("forwards everything the container should answer itself", () => {
  const forwarded: Array<[Record<string, string>, ArrayBuffer | null]> = [
    [HEADERS, null],
    [{...HEADERS, "mcp-protocol-version": "2025-11-25"}, listenBody({})],
    [{...HEADERS, "mcp-method": "tools/call"}, listenBody({})],
    [{...HEADERS, "accept": "application/json"}, listenBody({})],
    [{...HEADERS, "accept": "text/event-stream"}, listenBody({})],
    [HEADERS, new TextEncoder().encode("not json").buffer as ArrayBuffer],
    [HEADERS, listenBody({}, {method: "tools/list"})],
    [HEADERS, listenBody({}, {id: null})],
    [HEADERS, listenBody({}, {id: 1.5})],
    [HEADERS, listenBody({}, {params: {notifications: {}}})],
    [HEADERS, listenBody({}, {params: {notifications: {}, _meta: {...META, "io.modelcontextprotocol/protocolVersion": "2025-11-25"}}})],
    [HEADERS, listenBody({toolsListChanged: "yes"})],
    [HEADERS, listenBody({resourceSubscriptions: [1]})],
    [HEADERS, listenBody({tools_list_changed: true})],
    [HEADERS, listenBody([])],
  ];
  for (const [headers, body] of forwarded) assert.equal(listenAtEdge(new Headers(headers), body, FAST), null, JSON.stringify(headers));
});

test("recognizes the Containers library's plain-text failures only", () => {
  assert.ok(isContainerFailure(new Response("Failed to start container: x", {status: 500})));
  assert.ok(isContainerFailure(new Response("There is no Container instance available at this time.", {status: 503})));
  assert.ok(!isContainerFailure(Response.json({error: "x"}, {status: 500})));
  assert.ok(!isContainerFailure(new Response("ok", {status: 200})));
  assert.ok(!isContainerFailure(new Response("busy", {status: 429})));
});

test("retries once after a container failure or a thrown proxy error", async () => {
  const replies = [new Response("Container suddenly disconnected, try again", {status: 500}), Response.json({ok: true})];
  let calls = 0;
  const first = await fetchWithRetry(async () => replies[calls++], 1);
  assert.equal(calls, 2);
  assert.equal(first.status, 200);

  calls = 0;
  const second = await fetchWithRetry(async () => {
    if (calls++ === 0) throw new Error("Network connection lost.");
    return Response.json({ok: true});
  }, 1);
  assert.equal(calls, 2);
  assert.equal(second.status, 200);

  calls = 0;
  const json500 = await fetchWithRetry(async () => { calls++; return Response.json({error: "x"}, {status: 500}); }, 1);
  assert.equal(calls, 1);
  assert.equal(json500.status, 500);

  calls = 0;
  const still = await fetchWithRetry(async () => { calls++; return new Response("Failed to start container", {status: 500}); }, 1);
  assert.equal(calls, 2);
  assert.equal(still.status, 500);
});

// --- originFirst -------------------------------------------------------------

const ORIGIN = {ORIGIN_URL: "https://x-origin.example", ORIGIN_SECRET: "s3cret"};
type Call = {url: string; headers: Headers; method: string};

function withFetch(handler: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const calls: Call[] = [];
  const original = globalThis.fetch;
  globalThis.fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = String(input);
    calls.push({url, headers: new Headers(init.headers), method: init.method ?? "GET"});
    return handler(url, init);
  }) as typeof fetch;
  resetOriginProbes();
  return {calls, restore: () => { globalThis.fetch = original; }};
}

const json = (body: unknown, status = 200) => Response.json(body, {status});
const containerHeaders = () => new Headers({
  "Host": "container.internal", "Content-Type": "application/json", "CF-Connecting-IP": "203.0.113.9",
  "X-Forwarded-For": "203.0.113.9", "True-Client-IP": "203.0.113.9", "CF-IPCountry": "US", "User-Agent": "Claude-User",
});
const init = () => ({method: "POST", headers: containerHeaders(), body: new TextEncoder().encode("{}").buffer as ArrayBuffer});

test("sends directly to the origin in one fetch without a /health pre-probe or client IP headers", async () => {
  const mock = withFetch(() => json({result: "origin"}));
  try {
    let containerCalls = 0;
    const response = await originFirst(ORIGIN, "/mcp", init(), async () => { containerCalls++; return json({}); },
      {"X-Regulations-Key": "k"});
    assert.equal(response.headers.get("X-1102tools-Backend"), "origin");
    assert.deepEqual(await response.json(), {result: "origin"});
    assert.equal(containerCalls, 0);
    assert.equal(mock.calls.length, 1);  // optimistic: no /health pre-probe
    const call = mock.calls[0];
    assert.equal(call.url, "https://x-origin.example/mcp");
    assert.equal(call.headers.get("X-Origin-Auth"), "s3cret");
    assert.equal(call.headers.get("X-Regulations-Key"), "k");
    assert.equal(call.headers.get("Content-Type"), "application/json");
    for (const name of ["Host", "CF-Connecting-IP", "X-Forwarded-For", "True-Client-IP", "CF-IPCountry", "User-Agent"]) {
      assert.equal(call.headers.get(name), null, name);
    }
  } finally {
    mock.restore();
  }
});

test("trips the circuit breaker on network errors and skips the origin during cooldown", async () => {
  const mock = withFetch(() => { throw new TypeError("network"); });
  try {
    let now = 1_000_000;
    for (let i = 0; i < 3; i++) {
      const response = await originFirst(ORIGIN, "/mcp", init(), async () => json({result: "container"}), {}, {now: () => now, breakerMs: 30_000});
      assert.equal(response.headers.get("X-1102tools-Backend"), "container");
    }
    assert.equal(mock.calls.length, 1);
  } finally {
    mock.restore();
  }
});

test("trips the circuit breaker on non-JSON 530/500/403 origin failures and skips the origin", async () => {
  for (const [status, body] of [[530, "<html>Error 1033</html>"], [500, "Internal Server Error"], [403, "Forbidden"]] as const) {
    const mock = withFetch(() => new Response(body, {status, headers: {"Content-Type": "text/plain"}}));
    try {
      let containerCalls = 0;
      const send = async () => { containerCalls++; return json({result: "container"}); };
      assert.equal((await originFirst(ORIGIN, "/mcp", init(), send)).headers.get("X-1102tools-Backend"), "container");
      assert.equal((await originFirst(ORIGIN, "/mcp", init(), send)).headers.get("X-1102tools-Backend"), "container");
      assert.equal(containerCalls, 2);
      assert.equal(mock.calls.length, 1);  // failed once, then circuit open
    } finally {
      mock.restore();
    }
  }
});

test("trips the circuit breaker on timeout and recovers after cooldown", async () => {
  let fail = true;
  const mock = withFetch((_url, fetchInit) => {
    if (fail) {
      return new Promise<Response>((_resolve, reject) => {
        fetchInit.signal?.addEventListener("abort", () => reject(fetchInit.signal?.reason));
      });
    }
    return json({result: "origin"});
  });
  try {
    let now = 1_000_000;
    const opts = {now: () => now, breakerMs: 30_000, deadlineMs: 10};
    // 1. First request times out -> falls back to container, trips breaker.
    const r1 = await originFirst(ORIGIN, "/mcp", init(), async () => json({result: "container"}), {}, opts);
    assert.equal(r1.headers.get("X-1102tools-Backend"), "container");
    assert.deepEqual(await r1.json(), {result: "container"});
    assert.equal(mock.calls.length, 1);

    // 2. During cooldown (29.9s later), origin is skipped completely even though it would succeed.
    fail = false;
    now += 29_900;
    const r2 = await originFirst(ORIGIN, "/mcp", init(), async () => json({result: "container"}), {}, opts);
    assert.equal(r2.headers.get("X-1102tools-Backend"), "container");
    assert.equal(mock.calls.length, 1);

    // 3. After cooldown (30s elapsed), origin is tried again and succeeds.
    now += 100;
    const r3 = await originFirst(ORIGIN, "/mcp", init(), async () => assert.fail("container used"), {}, opts);
    assert.equal(r3.headers.get("X-1102tools-Backend"), "origin");
    assert.deepEqual(await r3.json(), {result: "origin"});
    assert.equal(mock.calls.length, 2);
  } finally {
    mock.restore();
  }
});

test("returns the server's own JSON errors instead of falling back or tripping the breaker", async () => {
  const mock = withFetch(() => json({error: "busy"}, 503));
  try {
    const r1 = await originFirst(ORIGIN, "/mcp", init(), async () => assert.fail("container used"));
    assert.equal(r1.status, 503);
    assert.equal(r1.headers.get("X-1102tools-Backend"), "origin");
    // Breaker stays closed on server JSON errors.
    const r2 = await originFirst(ORIGIN, "/mcp", init(), async () => assert.fail("container used"));
    assert.equal(r2.status, 503);
    assert.equal(mock.calls.length, 2);
  } finally {
    mock.restore();
  }
});

test("goes straight to the container when no origin is configured", async () => {
  const mock = withFetch(() => assert.fail("origin used"));
  try {
    for (const env of [{}, {ORIGIN_URL: "https://x-origin.example"}]) {
      const response = await originFirst(env, "/mcp", init(), async () => json({}));
      assert.equal(response.headers.get("X-1102tools-Backend"), "container");
    }
  } finally {
    mock.restore();
  }
});

test("treats only non-JSON gateway and tunnel answers as origin failures", () => {
  const text = (status: number) => new Response("x", {status, headers: {"Content-Type": "text/plain"}});
  for (const status of [403, 404, 500, 502, 503, 504, 520, 530]) assert.ok(isOriginFailure(text(status)), String(status));
  for (const status of [200, 400, 405, 406, 413, 429]) assert.ok(!isOriginFailure(text(status)), String(status));
  assert.ok(!isOriginFailure(json({}, 503)));
  // An origin server's own crash answers JSON, marked as its failure: the fallback answers.
  const crash = new Response('{"status":"error"}', {status: 500, headers: {"Content-Type": "application/json", [ORIGIN_FAILURE_HEADER]: "1"}});
  assert.ok(isOriginFailure(crash));
  // A normal JSON tool error (HTTP 200, isError) never is.
  assert.ok(!isOriginFailure(json({jsonrpc: "2.0", id: 1, result: {isError: true, content: [{type: "text", text: "x"}]}})));
});

test("on /health, remembers a release_sha mismatch and serves matching origin in one fetch", async () => {
  const healthInit = () => ({method: "GET", headers: containerHeaders(), body: null});
  const mismatch = withFetch(() => json({status: "ok", release_sha: "old"}));
  try {
    const r1 = await originFirst({...ORIGIN, RELEASE_SHA: "new"}, "/health", healthInit(), async () => json({status: "ok", release_sha: "new"}));
    assert.equal(r1.headers.get("X-1102tools-Backend"), "container");
    // A later call skips the origin: it is known to run another release.
    const r2 = await originFirst({...ORIGIN, RELEASE_SHA: "new"}, "/mcp", init(), async () => json({result: "container"}));
    assert.equal(r2.headers.get("X-1102tools-Backend"), "container");
    assert.equal(mismatch.calls.length, 1);
  } finally {
    mismatch.restore();
  }
  const same = withFetch(() => json({status: "ok", release_sha: "new"}));
  try {
    const response = await originFirst({...ORIGIN, RELEASE_SHA: "new"}, "/health", healthInit(), async () => assert.fail("container used"));
    assert.equal(response.headers.get("X-1102tools-Backend"), "origin");
    assert.deepEqual(await response.json(), {status: "ok", release_sha: "new", worker_release_sha: "new", origin_release: "current"});
    assert.equal(same.calls.length, 1);  // single fetch, no double-probe
  } finally {
    same.restore();
  }
});

test("AI platform addresses get the higher per-address limit", async () => {
  // Anthropic's outbound range (Claude users) and one of OpenAI's ChatGPT connector ranges.
  for (const address of ["160.79.106.12", "160.79.104.0", "160.79.111.255", "104.210.139.200"]) assert.equal(isAiPlatform(address), true, address);
  for (const address of ["160.79.112.1", "160.79.103.255", "136.50.132.183", "2600:100c::1", "unknown", "1.2.3", "300.1.1.1"]) {
    assert.equal(isAiPlatform(address), false, address);
  }
  const used: string[] = [];
  const limiter = (name: string, success = true) => ({limit: async ({key}: {key: string}) => (used.push(`${name}:${key}`), {success})});
  const request = (ip: string) => new Request("https://x.1102tools.com/mcp", {method: "POST", headers: {"CF-Connecting-IP": ip}});
  const env = {REQUEST_LIMITER: limiter("normal"), AI_LIMITER: limiter("ai")};
  assert.equal(await withinLimit(request("160.79.106.12"), env), true);
  assert.equal(await withinLimit(request("136.50.132.183"), env), true);
  // A Worker without AI_LIMITER keeps the normal limit for everyone.
  assert.equal(await withinLimit(request("160.79.106.12"), {REQUEST_LIMITER: limiter("normal")}), true);
  assert.equal(await withinLimit(request("8.8.8.8"), {REQUEST_LIMITER: limiter("normal", false), AI_LIMITER: limiter("ai")}), false);
  assert.deepEqual(used, ["ai:160.79.106.12", "normal:136.50.132.183", "normal:160.79.106.12", "normal:8.8.8.8"]);
});

test("limits each ChatGPT user like one address, trusting the ID only from platform addresses", async () => {
  const used: string[] = [];
  const counts = new Map<string, number>();
  const limiter = (name: string, max: number) => ({limit: async ({key}: {key: string}) => {
    used.push(`${name}:${key.startsWith("chatgpt-user:") ? "user" : key}`);
    const n = (counts.get(`${name}:${key}`) ?? 0) + 1;
    counts.set(`${name}:${key}`, n);
    return {success: n <= max};
  }});
  const env = {REQUEST_LIMITER: limiter("normal", 2), AI_LIMITER: limiter("ai", 600)};
  const call = (ip: string, subject?: string) => new Request("https://x.1102tools.com/mcp", {method: "POST",
    headers: {"CF-Connecting-IP": ip},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_awards", arguments: {}, ...(subject ? {_meta: {"openai/subject": subject}} : {})}})});
  const openai = "4.14.111.5";
  // One ChatGPT user gets the normal limit (2 here); another user on the same address is unaffected.
  assert.equal(await withinLimit(call(openai, "user-a"), env), true);
  assert.equal(await withinLimit(call(openai, "user-a"), env), true);
  const third = call(openai, "user-a");
  assert.equal(await withinLimit(third, env), false);
  assert.equal(await withinLimit(call(openai, "user-b"), env), true);
  // The request body is still readable by the handler afterwards.
  assert.equal(JSON.parse(await call(openai, "user-c").text()).params.name, "search_awards");
  // Over the per-user limit, the message names the limit instead of "busy".
  const message = await (await rateLimited(third, "USAspending", 20)).json() as {result: {content: {text: string}[]}};
  assert.equal(message.result.content[0].text, "You've reached the hosted USAspending limit of 20 calls per minute per person. Wait 60 seconds, then try again. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted");
  // Platform calls without an ID keep the address limit only.
  used.length = 0;
  assert.equal(await withinLimit(call(openai), env), true);
  assert.deepEqual(used, [`ai:${openai}`]);
  // An ID from any other address is ignored: the address limit applies.
  used.length = 0;
  assert.equal(await withinLimit(call("8.8.8.8", "made-up"), env), true);
  assert.deepEqual(used, ["normal:8.8.8.8"]);
  // The ID is hashed, never used as is.
  const hashed = await chatgptUser(call(openai, "user-a"));
  assert.match(hashed ?? "", /^[0-9a-f]{64}$/);
  assert.equal(await chatgptUser(call(openai)), null);
  assert.equal(await chatgptUser(new Request("https://x.1102tools.com/mcp", {method: "POST", body: "not json"})), null);
});

test("logs the names of a call's _meta labels and never their values", () => {
  const body = (message: unknown) => new TextEncoder().encode(JSON.stringify(message)).buffer as ArrayBuffer;
  const meta = {"openai/subject": "v1/secret-user-id", "openai/session": "secret-chat", "openai/locale": "en-US", "bad key; drop": 1};
  const call = body({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_awards", arguments: {}, _meta: meta}});
  assert.deepEqual(metaKeys(call), ["openai/locale", "openai/session", "openai/subject"]);
  assert.ok(!JSON.stringify(metaKeys(call)).includes("secret"));
  assert.deepEqual(metaKeys(body({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "x"}})), []);
  assert.deepEqual(metaKeys(body({jsonrpc: "2.0", id: 1, method: "tools/list", params: {_meta: meta}})), []);
  const many = Object.fromEntries(Array.from({length: 20}, (_, i) => [`k${String(i).padStart(2, "0")}`, i]));
  assert.equal(metaKeys(body({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "x", _meta: many}})).length, 12);
  assert.deepEqual(metaKeys(new TextEncoder().encode("not json").buffer as ArrayBuffer), []);
  assert.deepEqual(metaKeys(null), []);
});

test("logs the tool name of a tools/call and never its arguments", async () => {
  const body = (message: unknown) => new TextEncoder().encode(JSON.stringify(message)).buffer as ArrayBuffer;
  const call = body({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "keyword_search", arguments: {keyword: "secret words"}}});
  assert.equal(toolName(call), "keyword_search");
  assert.equal(toolName(body({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "Drop me; secret"}})), "other");
  assert.equal(toolName(body({jsonrpc: "2.0", id: 1, method: "tools/call", params: {}})), "other");
  assert.equal(toolName(body({jsonrpc: "2.0", id: 1, method: "tools/list"})), null);
  assert.equal(toolName(new TextEncoder().encode("not json").buffer as ArrayBuffer), null);
  assert.equal(toolName(null), null);

  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  try {
    const response = new Response("{}", {status: 200, headers: {"X-1102tools-Backend": "origin"}});
    await logToolCall("gsa-calc", call, response, Date.now() - 5, "Claude-User");
    await logToolCall("gsa-calc", body({jsonrpc: "2.0", id: 2, method: "tools/list"}), response, Date.now(), "Claude-User");
  } finally {
    console.log = original;
  }
  assert.equal(lines.length, 1);
  const line = JSON.parse(lines[0]);
  assert.match(line.rid, /^[0-9a-f]{24}$/);
  assert.deepEqual({...line, ms: 0, rid: "x"}, {event: "tool_call", rid: "x", service: "gsa-calc", tool: "keyword_search", client: "claude", backend: "origin", cache: null, origin_release: "current", status: 200, result: "unknown", upstream: null, ms: 0, meta: []});
  assert.ok(line.ms >= 0);
  assert.ok(!lines[0].includes("secret"));
});

test("labels the app from the User-Agent without keeping the string", () => {
  assert.equal(clientApp("Claude-User"), "claude");
  assert.equal(clientApp("openai-mcp/1.0.0"), "chatgpt");
  assert.equal(clientApp("Perplexity-MCP/1.0"), "perplexity");
  assert.equal(clientApp("claude-code/2.1.4 (cli)"), "claude-code");
  assert.equal(clientApp("openai-mcp/1.0.0 (Codex)"), "codex");
  assert.equal(clientApp("codex-mcp-client/0.46.0"), "codex");
  assert.equal(clientApp("curl/8.7.1"), "1102tools");
  assert.equal(clientApp("1102tools-release-guard/1"), "1102tools");
  assert.equal(clientApp("tedix-mcp-scanner/1.0"), "scanner");
  assert.equal(clientApp("OldRexTech-govcon-tools/1.0"), "other");
  assert.equal(clientApp("Mozilla/5.0 (Macintosh)"), "other");
  assert.equal(clientApp(null), "other");
});

test("names an unknown app by its first User-Agent word only", async () => {
  assert.equal(programName("Wallmad/0.3 (procurement-source-connector)"), "Wallmad");
  assert.equal(programName("OldRexTech-govcon-tools/1.0"), "OldRexTech-govcon-tools");
  assert.equal(programName("node"), "node");
  assert.equal(programName("python-httpx/0.28.1"), "python-httpx");
  assert.equal(programName("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"), "browser");
  assert.equal(programName("my app <script>/1"), "my");
  assert.equal(programName("x".repeat(80)), "x".repeat(40));
  assert.equal(programName(""), "unnamed");
  assert.equal(programName(null), "unnamed");

  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  try {
    const call = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_opportunities"}})).buffer as ArrayBuffer;
    const response = new Response("{}", {status: 200});
    await logToolCall("sam-gov", call, new Response("{}", {status: 200}), Date.now(), "Wallmad/0.3 (procurement-source-connector)");
    await logToolCall("sam-gov", call, new Response("{}", {status: 200}), Date.now(), "Claude-User");
  } finally {
    console.log = original;
  }
  assert.equal(JSON.parse(lines[0]).program, "Wallmad");
  assert.ok(!lines[0].includes("0.3") && !lines[0].includes("procurement"));
  assert.equal("program" in JSON.parse(lines[1]), false);
});

test("the D1 wrapper logs answered tools/call requests only", async () => {
  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  const post = (method: string, status: number) => withToolCallLog("sam-gov", async (request: Request) => {
    await request.text();
    return new Response("{}", {status, headers: {"X-1102tools-Cache": "hit"}});
  })(new Request("https://sam.1102tools.com/mcp", {
    method: "POST", headers: {"User-Agent": "openai-mcp/1.0.0"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method, params: {name: "search_opportunities", arguments: {q: "secret words"}}}),
  }), {});
  try {
    assert.equal((await post("tools/call", 200)).status, 200);
    await post("tools/list", 200);
    await post("tools/call", 429);
    // A per-minute limit answer to a tool call is a readable 200, marked so it isn't logged.
    const limited = await withToolCallLog("sam-gov", async (request: Request) => rateLimited(request, "SAM.gov", 120))(new Request("https://sam.1102tools.com/mcp", {
      method: "POST", headers: {"CF-Connecting-IP": "8.8.8.8"},
      body: JSON.stringify({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "search_opportunities"}}),
    }), {});
    assert.equal(limited.status, 200);
  } finally {
    console.log = original;
  }
  // The limit answer is logged once, as turned_away, never as a tool_call.
  assert.equal(lines.length, 2);
  assert.deepEqual({...JSON.parse(lines[0]), ms: 0, rid: "x"}, {event: "tool_call", rid: "x", service: "sam-gov", tool: "search_opportunities", client: "chatgpt", backend: null, cache: "hit", status: 200, result: "unknown", upstream: null, ms: 0, meta: []});
  assert.deepEqual(JSON.parse(lines[1]), {event: "turned_away", service: "sam-gov", wall: "person", tool: "search_opportunities", client: "other"});
  assert.ok(!lines.join("").includes("secret"));
});

test("each refusal names the limit that caused it, with no address or arguments", async () => {
  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  const call = (ip: string) => new Request("https://x.1102tools.com/mcp", {method: "POST",
    headers: {"CF-Connecting-IP": ip, "User-Agent": "Claude-User", "Content-Type": "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_awards", arguments: {keywords: "secret words"}}})});
  const body = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 3, method: "tools/call", params: {name: "search_awards"}})).buffer as ArrayBuffer;
  try {
    const person = await rateLimited(call("8.8.8.8"), "USAspending", 20);
    assert.equal(person.headers.get(WALL_HEADER), "person");
    const platform = await rateLimited(call("160.79.106.12"), "USAspending", 20);
    assert.equal(platform.headers.get(WALL_HEADER), "platform");
    logTurnedAway("USAspending", "shared", body, "openai-mcp/1.0.0");
    const busy = explainCapacity(new Response("{}", {status: 504}), body, "USAspending");
    assert.equal(busy.headers.get(WALL_HEADER), "busy");
    assert.equal(explainUnavailable(body, "USAspending").headers.get(WALL_HEADER), "down");
    await logToolCall("usaspending", body, busy, Date.now(), "Claude-User");
  } finally {
    console.log = original;
  }
  const events = lines.map(line => JSON.parse(line));
  assert.deepEqual(events.slice(0, 3), [
    {event: "turned_away", service: "usaspending", wall: "person", tool: "search_awards", client: "claude"},
    {event: "turned_away", service: "usaspending", wall: "platform", tool: "search_awards", client: "claude"},
    {event: "turned_away", service: "usaspending", wall: "shared", tool: "search_awards", client: "chatgpt"},
  ]);
  assert.equal(events[3].event, "tool_call");
  assert.equal(events[3].result, "tool_error");
  assert.equal(events[3].wall, "busy");
  const all = lines.join("");
  assert.ok(!all.includes("secret") && !all.includes("8.8.8.8") && !all.includes("160.79"));
});

test("an address over its limit gets a message the AI can relay", async () => {
  const call = (ip: string, body: unknown) => new Request("https://x.1102tools.com/mcp", {method: "POST",
    headers: {"CF-Connecting-IP": ip, "Content-Type": "application/json"}, body: JSON.stringify(body)});
  const tool = await rateLimited(call("8.8.8.8", {jsonrpc: "2.0", id: 7, method: "tools/call", params: {name: "x"}}), "USAspending", 20);
  assert.equal(tool.status, 200);
  assert.equal(tool.headers.get("Retry-After"), "60");
  const result = await tool.json() as any;
  assert.equal(result.id, 7);
  assert.equal(result.result.isError, true);
  assert.equal(result.result.content[0].text, "You've reached the hosted USAspending limit of 20 calls per minute from your connection. Wait 60 seconds, then try again. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted");
  assert.equal(tool.headers.get(TURNED_AWAY_HEADER), "1");
  const other = await rateLimited(call("8.8.8.8", {jsonrpc: "2.0", id: 1, method: "tools/list"}), "eCFR", 20);
  assert.equal(other.status, 429);
  assert.match((await other.json() as any).error.message, /eCFR limit of 20 calls per minute from your connection\. Wait 60 seconds/);
  const ai = await rateLimited(call("160.79.106.12", {jsonrpc: "2.0", id: 2, method: "tools/call"}), "GSA CALC+", 10);
  assert.equal((await ai.json() as any).result.content[0].text, "The hosted GSA CALC+ server is busy right now. Wait 60 seconds, then try again. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted");
  const garbled = await rateLimited(new Request("https://x.1102tools.com/mcp", {method: "POST", body: "not json"}), "eCFR", 20);
  assert.equal(garbled.status, 429);
});

test("a busy or timed-out backend answer is reworded for the AI", async () => {
  const body = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 3, method: "tools/call", params: {name: "x"}})).buffer;
  const busy = explainCapacity(Response.json({error: "Server busy"}, {status: 429}), body, "eCFR");
  assert.equal(busy.status, 200);
  const result = await busy.json() as any;
  assert.equal(result.id, 3);
  assert.equal(result.result.isError, true);
  assert.match(result.result.content[0].text, /^The hosted eCFR server is busy right now\. Wait 60 seconds, then try again\. .*#local-or-hosted$/);
  const late = explainCapacity(Response.json({error: "deadline"}, {status: 504}), null, "eCFR");
  assert.equal(late.status, 504);
  assert.match((await late.json() as any).error.message, /busy right now/);
  // Container library text that survived its retry becomes a readable answer.
  const down = explainCapacity(new Response("There is no Container instance available", {status: 503}), body, "eCFR");
  assert.equal(down.status, 200);
  const downText = (await down.json() as any).result.content[0].text;
  assert.match(downText, /^The hosted eCFR server is temporarily unavailable\. Wait 60 seconds, then try again\./);
  assert.ok(!downText.includes("Container"));
  const thrown = explainUnavailable(null, "eCFR");
  assert.equal(thrown.status, 503);
  assert.match((await thrown.json() as any).error.message, /temporarily unavailable/);
  const fine = Response.json({ok: true});
  assert.equal(explainCapacity(fine, body, "eCFR"), fine);
});

test("OpenAI's live connector list extends the built-in ranges, and failures keep the built-in list", async () => {
  const realFetch = globalThis.fetch;
  const prefixes = [{ipv4Prefix: "203.0.113.0/24"}, ...Array.from({length: 60}, (_, i) => ({ipv4Prefix: `198.51.${i}.0/24`}))];
  let calls = 0;
  try {
    resetLiveRanges();
    globalThis.fetch = (async (url: string) => (calls++, assert.equal(String(url), OPENAI_RANGES_URL), Response.json({prefixes}))) as any;
    assert.equal(await isAiPlatformLive("203.0.113.9"), true);
    assert.equal(await isAiPlatformLive("8.8.8.8"), false);
    assert.equal(await isAiPlatformLive("160.79.106.12"), true);
    assert.equal(calls, 1, "the list is fetched once, then reused");
    resetLiveRanges();
    globalThis.fetch = (async () => { throw new Error("offline"); }) as any;
    assert.equal(await isAiPlatformLive("203.0.113.9"), false);
    assert.equal(await isAiPlatformLive("160.79.106.12"), true, "built-in ranges still apply");
    resetLiveRanges();
    globalThis.fetch = (async () => Response.json({prefixes: [{ipv4Prefix: "203.0.113.0/24"}]})) as any;
    assert.equal(await isAiPlatformLive("203.0.113.9"), false, "a suspiciously short list is ignored");
  } finally {
    globalThis.fetch = realFetch;
    resetLiveRanges();
  }
});

test("tool calls are also counted exactly, per user, per platform address, or per address", async () => {
  const counter = new MinuteCounter();
  const keys: string[] = [];
  const ns: CounterNamespace = {
    idFromName: (name: string) => name,
    get: () => ({fetch: async (_url: string, init?: RequestInit) => {
      const {key, limit} = JSON.parse(String(init?.body));
      keys.push(key);
      return new Response(null, {status: counter.hit(key, limit, 60_000 * 5 + 1) ? 204 : 429});
    }}),
  };
  const open = {limit: async () => ({success: true})};
  const env = {REQUEST_LIMITER: open, AI_LIMITER: open, RATE_COUNTER: ns};
  const request = (ip: string, method = "tools/call", subject?: string) => new Request("https://x.1102tools.com/mcp", {method: "POST",
    headers: {"CF-Connecting-IP": ip, "Content-Type": "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method, params: {name: "x", arguments: {}, ...(subject ? {_meta: {"openai/subject": subject}} : {})}})});
  // A plain address gets exactly perMinute tool calls; the next one is turned away.
  for (let i = 0; i < 20; i++) assert.equal(await withinLimit(request("8.8.8.8"), env, 20), true);
  const over = request("8.8.8.8");
  assert.equal(await withinLimit(over, env, 20), false);
  assert.match((await (await rateLimited(over, "eCFR", 20)).json() as any).result.content[0].text, /20 calls per minute from your connection/);
  // Other requests aren't counted, and other addresses have their own tally.
  assert.equal(await withinLimit(request("8.8.8.8", "tools/list"), env, 20), true);
  assert.equal(await withinLimit(request("8.8.4.4"), env, 20), true);
  // ChatGPT users are counted one by one, and the message says per person.
  for (let i = 0; i < 20; i++) assert.equal(await withinLimit(request("4.14.111.5", "tools/call", "user-a"), env, 20), true);
  const person = request("4.14.111.5", "tools/call", "user-a");
  assert.equal(await withinLimit(person, env, 20), false);
  assert.match((await (await rateLimited(person, "eCFR", 20)).json() as any).result.content[0].text, /per person/);
  assert.equal(await withinLimit(request("4.14.111.5", "tools/call", "user-b"), env, 20), true);
  // A platform address without a user ID gets the platform tally (600), not 20.
  for (let i = 0; i < 25; i++) assert.equal(await withinLimit(request("160.79.106.12"), env, 20), true);
  // Keys are hashes: no address or user ID reaches the counter.
  assert.ok(keys.every(key => /^[0-9a-f]{64}$/.test(key)));
  // Without perMinute, or when the counter fails, nothing extra is enforced.
  assert.equal(await withinLimit(request("8.8.8.8"), env), true);
  const broken = {...env, RATE_COUNTER: {idFromName: () => "x", get: () => ({fetch: async () => { throw new Error("down"); }})}};
  const original = console.log;
  console.log = () => {};
  try {
    assert.equal(await withinLimit(request("8.8.8.8"), broken, 20), true);
  } finally {
    console.log = original;
  }
});

test("calls sent on to the Origin get their own, tighter count", async () => {
  const counter = new MinuteCounter();
  const ns: CounterNamespace = {
    idFromName: (name: string) => name,
    get: () => ({fetch: async (_url: string, init?: RequestInit) => {
      const {key, limit} = JSON.parse(String(init?.body));
      return new Response(null, {status: counter.hit(key, limit, 60_000 * 5 + 1) ? 204 : 429});
    }}),
  };
  const open = {limit: async () => ({success: true})};
  const env = {AI_LIMITER: open, RATE_COUNTER: ns};
  const call = (ip: string, subject?: string) => {
    const body = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 3, method: "tools/call",
      params: {name: "search_cfr", arguments: {}, ...(subject ? {_meta: {"openai/subject": subject}} : {})}})).buffer as ArrayBuffer;
    return {request: new Request("https://x.1102tools.com/mcp", {method: "POST", headers: {"CF-Connecting-IP": ip}}), body};
  };
  for (let i = 0; i < 2; i++) {
    const {request, body} = call("8.8.8.8");
    assert.equal(await withinOriginLimit(request, body, env, 2), true);
  }
  const over = call("8.8.8.8");
  assert.equal(await withinOriginLimit(over.request, over.body, env, 2), false);
  const answer = await originLimited(over.request, over.body, "eCFR", 2, "searches").json() as any;
  assert.equal(answer.id, 3);
  assert.match(answer.result.content[0].text, /limit of 2 calls per minute from your connection for searches\./);
  // A ChatGPT user is counted by ID and told "per person"; a platform address without one isn't counted here.
  for (let i = 0; i < 2; i++) {
    const {request, body} = call("4.14.111.5", "user-a");
    assert.equal(await withinOriginLimit(request, body, env, 2), true);
  }
  const person = call("4.14.111.5", "user-a");
  assert.equal(await withinOriginLimit(person.request, person.body, env, 2), false);
  assert.match((await originLimited(person.request, person.body, "eCFR", 2, "searches").json() as any).result.content[0].text, /per person/);
  for (let i = 0; i < 5; i++) {
    const {request, body} = call("160.79.106.12");
    assert.equal(await withinOriginLimit(request, body, env, 2), true);
  }
  // Not a tool call, or no counter: nothing to count.
  assert.equal(await withinOriginLimit(over.request, null, env, 2), true);
  assert.equal(await withinOriginLimit(over.request, over.body, {}, 2), true);
});

test("a minute's tallies reset when the minute ends", () => {
  const counter = new MinuteCounter();
  assert.equal(counter.hit("k", 1, 60_000), true);
  assert.equal(counter.hit("k", 1, 60_001), false);
  assert.equal(counter.hit("k", 1, 120_000), true);
});

test("the RateCounter object answers 204 within the limit and 429 over it", async () => {
  const counter = new RateCounter();
  const hit = () => counter.fetch(new Request("https://rate-counter/hit", {method: "POST", body: JSON.stringify({key: "k", limit: 2})}));
  assert.equal((await hit()).status, 204);
  assert.equal((await hit()).status, 204);
  assert.equal((await hit()).status, 429);
  assert.equal((await counter.fetch(new Request("https://rate-counter/hit", {method: "POST", body: "{}"}))).status, 400);
});

test("labels how a tool call turned out without keeping the answer", async () => {
  const answer = (result: unknown) => JSON.stringify({jsonrpc: "2.0", id: 1, result});
  const text = (words: string, isError = false) => answer({content: [{type: "text", text: words}], isError});
  const structured = (value: unknown) => answer({content: [{type: "text", text: JSON.stringify(value)}], structuredContent: value});
  // Found something.
  assert.deepEqual(callResult(structured({count: 3, results: [{}, {}, {}]})), {result: "ok", upstream: null});
  assert.deepEqual(callResult(text(JSON.stringify({occ_code: "151252", wages: {}}))), {result: "ok", upstream: null});
  // Worked, found nothing: the shapes the nine servers send back.
  assert.equal(callResult(text(JSON.stringify({data: [], meta: {totalElements: 0}, no_data: true}))).result, "empty");
  assert.equal(callResult(text(JSON.stringify({total_matches: 0, returned: 0, results: []}))).result, "empty");
  assert.equal(callResult(text(JSON.stringify({summary: "No record matched these filters in the public file."}))).result, "empty");
  assert.equal(callResult(text(JSON.stringify({results: [], page_metadata: {page: 1, hasNext: false}}))).result, "empty");
  assert.equal(callResult(structured({results: [], meta: {total_pages: 0, total_count: 0}})).result, "empty");
  assert.equal(callResult(structured({description: "Documents matching 'x'", count: 0, results: []})).result, "empty");
  assert.equal(callResult(text(JSON.stringify({hits: {total: {value: 0}, hits: []}}))).result, "empty");
  assert.equal(callResult(structured({query: {city: "x"}, status: "unresolved", note: "GSA did not recognize it"})).result, "empty");
  assert.equal(callResult(structured({count: 0, total_matches: 0, results: [], warnings: []})).result, "empty");
  // The tool answered with an error.
  // Asked for something that doesn't exist.
  assert.deepEqual(callResult(text("Error executing tool get_document_detail: HTTP 404: Resource not found.", true)), {result: "not_found", upstream: 404});
  assert.equal(callResult(text("Error executing tool get_opportunity: No notice found for that ID.", true)).result, "not_found");
  assert.equal(callResult(text("Section 52.999-1 does not exist in this title.", true)).result, "not_found");
  // The request was missing something or had a wrong value (what directory bots usually send).
  assert.equal(callResult(text("Error executing tool search_awards: search_awards requires at least one filter beyond award_type.", true)).result, "bad_input");
  assert.equal(callResult(text("Error executing tool search_awards: 1 validation error for search_awardsArguments\naward_type\n  Input should be 'contracts', 'idvs'", true)).result, "bad_input");
  assert.equal(callResult(text("Error executing tool get_cfr_content: title_number must be between 1 and 50. Got 99.", true)).result, "bad_input");
  assert.deepEqual(callResult(text("Invalid NAICS code '12'.", true)), {result: "bad_input", upstream: null});
  assert.deepEqual(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, error: {code: -32602, message: "Invalid params"}})), {result: "bad_input", upstream: null});
  // Anything else is a tool error worth a look.
  assert.deepEqual(callResult(text("Error executing tool search_cfr: 'NoneType' object has no attribute 'get'", true)), {result: "tool_error", upstream: null});
  assert.deepEqual(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, error: {code: -32603, message: "Internal error"}})), {result: "tool_error", upstream: null});
  // SAM.gov validation and missing-attachment ToolErrors classify as bad_input / not_found, not tool_error.
  for (const msg of [
    "attachment_offset and attachment_max_chars require attachment_index or attachment_filename.",
    "Pass either attachment_index or attachment_filename, not both.",
    "Pass notice_id or solicitation_number.",
    "notice_id must be the 32-character hexadecimal notice ID from SAM.gov.",
    "posted_from must be on or before posted_to.",
    "sort must be deadline, newest, or relevance.",
    "sort=relevance needs keywords.",
    "keywords has no searchable words.",
    "include_archived must be true or false.",
    "agency is longer than 200 characters.",
    "naics_codes accepts at most 20 values.",
    'naics_codes: "99" is not a 6-digit NAICS code.',
    'business_type_code="A6" is an SBA certification code (8(a)). SAM.gov filters SBA certifications through a separate parameter; pass it as sba_business_type_code instead.',
    "include_sections supports only public entityRegistration, coreData, assertions, or All.",
    "Name must contain a meaningful name beyond punctuation and company suffixes.",
    "uei contains a control character. Remove the offending character and retry.",
  ]) {
    assert.equal(callResult(text(JSON.stringify({error: msg}), true)).result, "bad_input", msg);
  }
  assert.equal(
    callResult(text(JSON.stringify({error: 'No extracted attachment matches filename "missing.pdf". Check attachments.files for available filenames.'}), true)).result,
    "not_found",
  );
  // Real SAM.gov outages and refresh states remain tool_error.
  for (const msg of [
    "SAM.gov data is temporarily unavailable. Try again in a minute.",
    "SAM.gov public entity data is refreshing. Try again in about 30 minutes; confirm current registration on SAM.gov.",
    "Attachments are temporarily unavailable. Try again in a minute or open the sam.gov link for official documents.",
    "SAM.gov 6-year historical archive is temporarily unavailable. Live active notices are still searchable (omit include_archived or set include_archived to false).",
  ]) {
    assert.equal(callResult(text(JSON.stringify({error: msg}), true)).result, "tool_error", msg);
  }
  // The government site failed or rate limited us.
  assert.deepEqual(callResult(text("The government's Regulations.gov API isn't responding right now (timed out). This is on the government's side.", true)), {result: "upstream_error", upstream: null});
  assert.deepEqual(callResult(text("HTTP 503: Service Unavailable", true)), {result: "upstream_error", upstream: 503});
  assert.deepEqual(callResult(text("The government's Regulations.gov API is limiting how often it can be asked. Wait a few minutes.", true)), {result: "upstream_error", upstream: 429});
  // An event-stream answer reads the same way; anything unreadable is "unknown".
  assert.equal(callResult(`event: message\ndata: ${structured({count: 0, results: []})}\n\n`).result, "empty");
  assert.equal(callResult("not json").result, "unknown");

  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  const call = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_documents", arguments: {search_term: "secret words"}}})).buffer as ArrayBuffer;
  const body = text("HTTP 404: secret answer text", true);
  let back: Response;
  try {
    back = await logToolCall("regulations-gov", call, new Response(body, {status: 200, headers: {"Content-Type": "application/json"}}), Date.now(), "Claude-User");
  } finally {
    console.log = original;
  }
  const line = JSON.parse(lines[0]);
  assert.equal(line.result, "not_found");
  assert.equal(line.upstream, 404);
  assert.ok(!lines[0].includes("secret"));
  // The AI app still gets the whole answer.
  assert.equal(await back.text(), body);
  assert.equal(back.headers.get("Content-Type"), "application/json");
  assert.equal("scope" in line, false);
});

test("logToolCall records X-1102tools-Scope, Archive-Yield, Edits, Params, and calls onRecord", async () => {
  const lines: string[] = [];
  const recorded: any[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  const call = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_opportunities", arguments: {include_archived: true, posted_from: "2021-01-01"}}})).buffer as ArrayBuffer;
  const body = JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: JSON.stringify({total_matches: 4, notices: [{}]})}]}});
  try {
    await logToolCall(
      "sam-gov",
      call,
      new Response(body, {
        status: 200,
        headers: {
          "Content-Type": "application/json",
          "X-1102tools-Scope": "archived_older",
          "X-1102tools-Archive-Yield": "archived_only",
          "X-1102tools-Edits": "1",
          "X-1102tools-Params": "include_archived,posted_from",
        },
      }),
      Date.now(),
      "Claude-User",
      r => recorded.push(r),
    );
  } finally {
    console.log = original;
  }
  const line = JSON.parse(lines[0]);
  assert.equal(line.tool, "search_opportunities");
  assert.equal(line.scope, "archived_older");
  assert.equal(line.archive_yield, "archived_only");
  assert.equal(line.edits, true);
  assert.deepEqual(line.params, ["include_archived", "posted_from"]);
  assert.equal(line.result, "ok");
  assert.equal(recorded.length, 1);
  assert.equal(recorded[0].archive_yield, "archived_only");
  assert.ok(!lines[0].includes("2021-01-01"));
});

test("logToolCall records the X-1102tools-Answer path as an aggregate field only", async () => {
  const call = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_awards", arguments: {keywords: ["secret-term"]}}})).buffer as ArrayBuffer;
  const body = JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "{}"}]}});
  const record = async (answer: string | null) => {
    const lines: string[] = [];
    const original = console.log;
    console.log = (line: string) => { lines.push(line); };
    try {
      const headers: Record<string, string> = {"Content-Type": "application/json"};
      if (answer !== null) headers["X-1102tools-Answer"] = answer;
      await logToolCall("usaspending", call, new Response(body, {status: 200, headers}), Date.now(), "Claude-User");
    } finally {
      console.log = original;
    }
    assert.ok(!lines[0].includes("secret-term"));
    return JSON.parse(lines[0]);
  };
  assert.equal((await record("copy")).answer, "copy");
  assert.equal((await record("live")).answer, "live");
  const removed = await record("removed");
  assert.equal(removed.answer, "removed");
  // A removed-tool notice is not counted as a success.
  assert.equal(removed.result, "removed");
  assert.equal((await record("copy")).result, "empty");
  assert.equal("answer" in (await record(null)), false);
  assert.equal("answer" in (await record("something-else")), false);
});

test("withEdgeCache caches successful JSON and SSE tool calls, rewrites id, and never caches errors", async () => {
  const store = new Map<string, {body: string; control: string}>();
  const cache = {
    match: async (key: Request) => {
      const entry = store.get(key.url);
      return entry ? new Response(entry.body, {headers: {"Cache-Control": entry.control}}) : undefined;
    },
    put: async (key: Request, res: Response) => {
      store.set(key.url, {body: await res.text(), control: res.headers.get("Cache-Control") ?? ""});
    },
  };
  const enc = (obj: unknown) => new TextEncoder().encode(JSON.stringify(obj)).buffer as ArrayBuffer;
  let originCalls = 0;

  // 1. SSE response from FastMCP is cached and served as JSON with caller's id on hit.
  const req1 = enc({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_award_detail", arguments: {b: 2, a: 1}}});
  const sseBody = `event: message\ndata: ${JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "{\"award\":123}"}]}})}\n\n`;
  const miss = await withEdgeCache(
    req1,
    {service: "usaspending", ttl: {get_award_detail: 43200}, release: "r1", cache},
    async () => {
      originCalls++;
      return new Response(sseBody, {status: 200, headers: {"Content-Type": "text/event-stream", "X-1102tools-Backend": "origin"}});
    },
  );
  assert.equal(miss.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(originCalls, 1);

  // Same args in different key order, different JSON-RPC id -> cache hit!
  const req2 = enc({jsonrpc: "2.0", id: 99, method: "tools/call", params: {name: "get_award_detail", arguments: {a: 1, b: 2}}});
  const hit = await withEdgeCache(
    req2,
    {service: "usaspending", ttl: {get_award_detail: 43200}, release: "r1", cache},
    async () => { originCalls++; throw new Error("should not call origin"); },
  );
  assert.equal(hit.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(hit.headers.get("X-1102tools-Backend"), "edge-cache");
  assert.equal(originCalls, 1);
  const hitJson = await hit.json() as any;
  assert.equal(hitJson.id, 99);
  assert.equal(hitJson.result.content[0].text, "{\"award\":123}");

  // 2. isError responses are never cached.
  const reqErr = enc({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "get_award_detail", arguments: {award_id: "bad"}}});
  const errBody = JSON.stringify({jsonrpc: "2.0", id: 2, result: {content: [{type: "text", text: "HTTP 503"}], isError: true}});
  await withEdgeCache(
    reqErr,
    {service: "usaspending", ttl: {get_award_detail: 43200}, release: "r1", cache},
    async () => { originCalls++; return new Response(errBody, {status: 200, headers: {"Content-Type": "application/json"}}); },
  );
  await withEdgeCache(
    reqErr,
    {service: "usaspending", ttl: {get_award_detail: 43200}, release: "r1", cache},
    async () => { originCalls++; return new Response(errBody, {status: 200, headers: {"Content-Type": "application/json"}}); },
  );
  assert.equal(originCalls, 3);

  // 3. TTL 0 skips cache completely.
  const reqSkip = enc({jsonrpc: "2.0", id: 3, method: "tools/call", params: {name: "get_access_status", arguments: {}}});
  const skipped = await withEdgeCache(
    reqSkip,
    {service: "regulations-gov", ttl: {get_access_status: 0}, defaultTtl: 900, cache},
    async () => { originCalls++; return new Response("{}", {status: 200}); },
  );
  assert.equal(skipped.headers.get("X-1102tools-Cache"), null);
  assert.equal(originCalls, 4);
});

test("a failed or short live AI-range fetch is logged, not swallowed; the built-in list parses whole", async () => {
  const realFetch = globalThis.fetch;
  const realLog = console.log;
  const logged: any[] = [];
  try {
    console.log = (line: string) => { try { logged.push(JSON.parse(line)); } catch { logged.push(line); } };
    resetLiveRanges();
    globalThis.fetch = (async () => { throw new TypeError("network down"); }) as any;
    assert.equal(await isAiPlatformLive("203.0.113.9"), false);
    resetLiveRanges();
    globalThis.fetch = (async () => new Response("nope", {status: 503})) as any;
    assert.equal(await isAiPlatformLive("203.0.113.9"), false);
    resetLiveRanges();
    globalThis.fetch = (async () => Response.json({prefixes: [{ipv4Prefix: "203.0.113.0/24"}]})) as any;
    assert.equal(await isAiPlatformLive("203.0.113.9"), false);
    const events = logged.filter(e => e?.event === "ai_ranges_refresh_failed");
    assert.deepEqual(events.map(e => e.reason), ["error", "http_status", "short_list"]);
    assert.equal(events[0].error, "TypeError");
    assert.equal(events[1].status, 503);
    assert.equal(events[2].ranges, 1);
    assert.ok(events[0].built_in >= 300, "the built-in fallback list is the refreshed one (283 OpenAI ranges was from October)");
  } finally {
    globalThis.fetch = realFetch;
    console.log = realLog;
    resetLiveRanges();
  }
  // Every built-in range parses (PARSED_RANGES would hold a null otherwise): spot-check both ends.
  assert.equal(isAiPlatform("160.79.106.12"), true);
  assert.equal(isAiPlatform("8.8.8.8"), false);
});

test("isOriginFailure treats non-JSON 500 as an origin failure", () => {
  assert.equal(isOriginFailure(new Response("<html>500</html>", {status: 500, headers: {"Content-Type": "text/html"}})), true);
  assert.equal(isOriginFailure(Response.json({error: "boom"}, {status: 500})), false);
});

test("isAiPlatformLive refreshes in waitUntil without blocking cold isolates", async () => {
  const realFetch = globalThis.fetch;
  const prefixes = [{ipv4Prefix: "203.0.113.0/24"}, ...Array.from({length: 60}, (_, i) => ({ipv4Prefix: `198.51.${i}.0/24`}))];
  const pending: Promise<unknown>[] = [];
  let release!: () => void;
  const gate = new Promise<void>(r => { release = r; });
  try {
    resetLiveRanges();
    globalThis.fetch = (async () => { await gate; return Response.json({prefixes}); }) as any;
    const hit = await isAiPlatformLive("203.0.113.9", p => pending.push(p));
    assert.equal(hit, false, "returns immediately without blocking on fetch");
    assert.equal(pending.length, 1);
    release();
    await Promise.all(pending);
    assert.equal(await isAiPlatformLive("203.0.113.9", p => pending.push(p)), true, "subsequent call sees refreshed list");
  } finally {
    globalThis.fetch = realFetch;
    resetLiveRanges();
  }
});

test("withEdgeCache schedules cache.put via waitUntil and withinLocalLimit/withinExactLimit split DO calls", async () => {
  const store = new Map<string, Response>();
  const cache = {
    async match(req: Request) { return store.get(req.url)?.clone(); },
    async put(req: Request, res: Response) { store.set(req.url, res.clone()); },
  };
  const pending: Promise<unknown>[] = [];
  const enc = (v: unknown) => new TextEncoder().encode(JSON.stringify(v)).buffer as ArrayBuffer;
  const body = enc({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "t", arguments: {}}});
  const res = await withEdgeCache(
    body,
    {service: "test", ttl: 60, cache, waitUntil: p => pending.push(p)},
    async () => Response.json({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "ok"}]}}),
  );
  assert.equal(res.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(pending.length, 1);
  await Promise.all(pending);
  assert.equal(store.size, 1);

  let doCalls = 0;
  const counter = new MinuteCounter();
  const ns: CounterNamespace = {
    idFromName: (name: string) => name,
    get: () => ({fetch: async (_url: string, init?: RequestInit) => {
      doCalls++;
      const {key, limit} = JSON.parse(String(init?.body));
      return new Response(null, {status: counter.hit(key, limit, 60_000 * 5 + 1) ? 204 : 429});
    }}),
  };
  const open = {limit: async () => ({success: true})};
  const req = new Request("https://x.1102tools.com/mcp", {method: "POST", headers: {"CF-Connecting-IP": "8.8.8.8"}, body});
  assert.equal(await withinLocalLimit(req, {REQUEST_LIMITER: open, AI_LIMITER: open}), true);
  assert.equal(doCalls, 0);
  assert.equal(await withinExactLimit(req, body, {AI_LIMITER: open, RATE_COUNTER: ns}, 2), true);
  assert.equal(doCalls, 1);
});

test("withEdgeCache bypasses non-object arguments, isolates variant, and skips incomplete results", async () => {
  const store = new Map<string, Response>();
  const cache = {
    async match(req: Request) { return store.get(req.url)?.clone(); },
    async put(req: Request, res: Response) { store.set(req.url, res.clone()); },
  };
  const enc = (v: unknown) => new TextEncoder().encode(JSON.stringify(v)).buffer as ArrayBuffer;

  // Non-object arguments bypass cache completely
  let originCalls = 0;
  const badArgsBody = enc({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "t", arguments: ["bogus"]}});
  const badRes = await withEdgeCache(
    badArgsBody,
    {service: "test", ttl: 60, cache},
    async () => { originCalls++; return Response.json({jsonrpc: "2.0", id: 1, error: {code: -32602, message: "Invalid params"}}); },
  );
  assert.equal(originCalls, 1);
  assert.equal(badRes.headers.get("X-1102tools-Cache"), null);
  assert.equal(store.size, 0);

  // Protocol variant isolates cache keys
  const okBody = enc({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "t", arguments: {}}});
  await withEdgeCache(
    okBody,
    {service: "test", ttl: 60, variant: "legacy", cache},
    async () => Response.json({jsonrpc: "2.0", id: 2, result: {content: [{type: "text", text: "legacy"}]}}),
  );
  const modRes = await withEdgeCache(
    okBody,
    {service: "test", ttl: 60, variant: "modern", cache},
    async () => Response.json({jsonrpc: "2.0", id: 2, result: {resultType: "complete", content: [{type: "text", text: "modern"}]}}),
  );
  assert.equal(modRes.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(store.size, 2);

  // Truncated / no-edge-cache responses are not cached
  const truncBody = enc({jsonrpc: "2.0", id: 3, method: "tools/call", params: {name: "t2", arguments: {}}});
  await withEdgeCache(
    truncBody,
    {service: "test", ttl: 60, cache},
    async () => Response.json({jsonrpc: "2.0", id: 3, result: {content: [{type: "text", text: '{"program_activity_list_complete":false}'}]}}),
  );
  assert.equal(store.size, 2);
});

test("originFirst falls back on X-1102tools-Release mismatch for POST /mcp", async () => {
  const origFetch = globalThis.fetch;
  try {
    let containerCalls = 0;
    globalThis.fetch = (async () => new Response(
      JSON.stringify({jsonrpc: "2.0", id: 1, result: {}}),
      {status: 200, headers: {"Content-Type": "application/json", "X-1102tools-Release": "old-sha"}},
    )) as typeof fetch;
    const res = await originFirst(
      {ORIGIN_URL: "https://origin-release-mcp-test.example", ORIGIN_SECRET: "sec", RELEASE_SHA: "new-sha"},
      "/mcp",
      {method: "POST", headers: new Headers(), body: new TextEncoder().encode("{}").buffer as ArrayBuffer},
      async () => { containerCalls++; return Response.json({jsonrpc: "2.0", id: 1, result: {from: "container"}}); },
    );
    assert.equal(containerCalls, 1);
    assert.equal(res.headers.get("X-1102tools-Backend"), "container");
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("callResult classifies USAspending validation phrases as bad_input", () => {
  for (const msg of [
    "keywords cannot be empty",
    "query contains control characters",
    "award_type_codes was passed as an empty array",
    "limit exceeds maximum of 100",
    "time_period_start is after time_period_end",
    "recipient_uei takes a UEI or DUNS",
    "FA865021C0001 is not an IDV PIID",
  ]) {
    const out = callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result: {isError: true, content: [{type: "text", text: msg}]}}));
    assert.equal(out.result, "bad_input", `expected bad_input for: ${msg}`);
  }
});

// --- SHR regression tests ----------------------------------------------------

test("SHR-1: withinLocalLimit accepts pre-read body after request.body is drained and toolCall guards bodyUsed", async () => {
  const counts = new Map<string, number>();
  const limiter = (name: string, max: number) => ({limit: async ({key}: {key: string}) => {
    const n = (counts.get(`${name}:${key}`) ?? 0) + 1;
    counts.set(`${name}:${key}`, n);
    return {success: n <= max};
  }});
  const env = {REQUEST_LIMITER: limiter("normal", 1), AI_LIMITER: limiter("ai", 600)};
  const makeReq = (ip: string, subject?: string) => new Request("https://x.1102tools.com/mcp", {
    method: "POST",
    headers: {"CF-Connecting-IP": ip, "Content-Type": "application/json"},
    body: JSON.stringify({
      jsonrpc: "2.0", id: 1, method: "tools/call",
      params: {name: "search_documents", arguments: {}, ...(subject ? {_meta: {"openai/subject": subject}} : {})},
    }),
  });

  // Drain request.body first (as regulations-gov does), then call withinLocalLimit on AI platform IPs.
  const claudeReq = makeReq("160.79.106.12");
  const claudeBody = await readBounded(claudeReq);
  assert.equal(claudeReq.bodyUsed, true);
  assert.equal(await withinLocalLimit(claudeReq, env, undefined, claudeBody), true);
  // Even without passing body, an already-drained request must not throw TypeError.
  assert.equal(await withinLocalLimit(claudeReq, env), true);
  assert.equal(await chatgptUser(claudeReq), null);

  // With pre-read body on OpenAI IP, per-user ChatGPT rate limit is still enforced.
  const gpt1 = makeReq("4.14.111.5", "user-shr1");
  const gpt1Body = await readBounded(gpt1);
  assert.equal(await withinLocalLimit(gpt1, env, undefined, gpt1Body), true);

  const gpt2 = makeReq("4.14.111.5", "user-shr1");
  const gpt2Body = await readBounded(gpt2);
  assert.equal(await withinLocalLimit(gpt2, env, undefined, gpt2Body), false);
});

test("SHR-8: withEdgeCache isolates 2026-07-28 vs handshake protocol variants and validates 2026-07-28 headers", async () => {
  const store = new Map<string, Response>();
  const cache = {
    async match(req: Request) { return store.get(req.url)?.clone(); },
    async put(req: Request, res: Response) { store.set(req.url, res.clone()); },
  };
  const enc = (v: unknown) => new TextEncoder().encode(JSON.stringify(v)).buffer as ArrayBuffer;
  const body = enc({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_award_detail", arguments: {id: "A1"}}});

  // 1. Legacy handshake request populates handshake bucket.
  const legacyReq = new Request("https://x.1102tools.com/mcp", {
    method: "POST",
    headers: {"Accept": "application/json", "MCP-Protocol-Version": "2025-11-25"},
  });
  const legacyMiss = await withEdgeCache(
    body,
    {service: "usaspending", ttl: 60, variant: "2026-12-14", request: legacyReq, cache},
    async () => Response.json({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "legacy"}]}}),
  );
  assert.equal(legacyMiss.headers.get("X-1102tools-Cache"), "miss");

  // 2. Valid 2026-07-28 request must MISS the handshake cache and populate its own bucket.
  const modernReq = new Request("https://x.1102tools.com/mcp", {
    method: "POST",
    headers: {
      "Accept": "application/json",
      "MCP-Protocol-Version": "2026-07-28",
      "mcp-method": "tools/call",
      "mcp-name": "get_award_detail",
    },
  });
  const modernMiss = await withEdgeCache(
    body,
    {service: "usaspending", ttl: 60, variant: "2026-12-14", request: modernReq, cache},
    async () => Response.json({jsonrpc: "2.0", id: 1, result: {resultType: "complete", content: [{type: "text", text: "modern"}]}}),
  );
  assert.equal(modernMiss.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(store.size, 2);

  // Second valid 2026-07-28 call hits the 2026-07-28 bucket (also works with base64 mcp-name).
  const modernB64Req = new Request("https://x.1102tools.com/mcp", {
    method: "POST",
    headers: {
      "Accept": "application/json",
      "MCP-Protocol-Version": "2026-07-28",
      "mcp-method": "tools/call",
      "mcp-name": `=?base64?${btoa("get_award_detail")}?=`,
    },
  });
  const modernHit = await withEdgeCache(
    body,
    {service: "usaspending", ttl: 60, variant: "2026-12-14", request: modernB64Req, cache},
    async () => assert.fail("origin should not be called on valid 2026-07-28 cache hit"),
  );
  assert.equal(modernHit.headers.get("X-1102tools-Cache"), "hit");
  assert.equal((await modernHit.json() as any).result.resultType, "complete");

  // 3. Malformed 2026-07-28 headers (missing or mismatched mcp-method / mcp-name) MUST bypass cache.
  for (const badHeaders of [
    {"Accept": "application/json", "MCP-Protocol-Version": "2026-07-28"},
    {"Accept": "application/json", "MCP-Protocol-Version": "2026-07-28", "mcp-method": "tools/list", "mcp-name": "get_award_detail"},
    {"Accept": "application/json", "MCP-Protocol-Version": "2026-07-28", "mcp-method": "tools/call", "mcp-name": "wrong_tool"},
  ]) {
    let originCalls = 0;
    const badRes = await withEdgeCache(
      body,
      {service: "usaspending", ttl: 60, variant: "2026-12-14", request: new Request("https://x.1102tools.com/mcp", {method: "POST", headers: badHeaders}), cache},
      async () => {
        originCalls++;
        return Response.json({jsonrpc: "2.0", id: 1, error: {code: -32020, message: "HEADER_MISMATCH"}}, {status: 400});
      },
    );
    assert.equal(originCalls, 1);
    assert.equal(badRes.status, 400);
    assert.equal(badRes.headers.get("X-1102tools-Cache"), null);
  }
});

test("SHR-2: rateLimited bounds chunked POST bodies via readBounded without unbounded .text()", async () => {
  // Chunked stream > MAX_BODY_BYTES (no Content-Length header) stops reading at cap.
  let chunksProduced = 0;
  const chunk = new Uint8Array(16384).fill(97); // 16 KB
  const hugeStream = new ReadableStream<Uint8Array>({
    pull(controller) {
      chunksProduced++;
      if (chunksProduced > 100) {
        controller.close();
        return;
      }
      controller.enqueue(chunk);
    },
  });
  const req = new Request("https://x.1102tools.com/mcp", {
    method: "POST",
    headers: {"CF-Connecting-IP": "8.8.8.8", "Content-Type": "application/json"},
    body: hugeStream,
    duplex: "half",
  } as RequestInit);
  const res = await rateLimited(req, "Federal Register", 20);
  assert.equal(res.status, 429);
  assert.ok(chunksProduced < 10, `expected bounded read to stop early, got ${chunksProduced} chunks`);

  // Small chunked POST (no Content-Length) still extracts JSON-RPC id/method.
  const smallPayload = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 42, method: "tools/call", params: {name: "x"}}));
  const smallStream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(smallPayload);
      controller.close();
    },
  });
  const smallReq = new Request("https://x.1102tools.com/mcp", {
    method: "POST",
    headers: {"CF-Connecting-IP": "8.8.8.8", "Content-Type": "application/json"},
    body: smallStream,
    duplex: "half",
  } as RequestInit);
  const smallRes = await rateLimited(smallReq, "Federal Register", 20);
  assert.equal(smallRes.status, 200);
  assert.equal((await smallRes.json() as any).id, 42);
});

test("SHR-5: withEdgeCache and logToolCall bound chunked responses at MAX_RESULT_BYTES while streaming full body", async () => {
  const totalBytes = MAX_RESULT_BYTES + 16384;
  const makeChunkedResponse = () => {
    const chunkSize = 65536;
    let sent = 0;
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (sent >= totalBytes) {
          controller.close();
          return;
        }
        const n = Math.min(chunkSize, totalBytes - sent);
        controller.enqueue(new Uint8Array(n).fill(65)); // 'A'
        sent += n;
      },
    });
    return new Response(stream, {status: 200, headers: {"Content-Type": "application/json"}});
  };

  // withEdgeCache skips caching > MAX_RESULT_BYTES chunked response but returns every byte.
  const store = new Map<string, Response>();
  const cache = {
    async match(req: Request) { return store.get(req.url)?.clone(); },
    async put(req: Request, res: Response) { store.set(req.url, res.clone()); },
  };
  const body = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "big", arguments: {}}})).buffer as ArrayBuffer;
  const cachedRes = await withEdgeCache(body, {service: "test", ttl: 60, cache}, async () => makeChunkedResponse());
  assert.equal(store.size, 0);
  assert.equal(cachedRes.headers.get("X-1102tools-Cache"), "miss");
  assert.equal((await cachedRes.arrayBuffer()).byteLength, totalBytes);

  // logToolCall logs result "unknown" for > MAX_RESULT_BYTES chunked response and returns every byte.
  const lines: string[] = [];
  const origLog = console.log;
  console.log = (line: string) => { lines.push(line); };
  let loggedRes: Response;
  try {
    loggedRes = await logToolCall("test", body, makeChunkedResponse(), Date.now(), "Claude-User");
  } finally {
    console.log = origLog;
  }
  assert.equal(JSON.parse(lines[0]).result, "unknown");
  assert.equal((await loggedRes.arrayBuffer()).byteLength, totalBytes);
});

test("SHR-6: originFirst strips untrusted X-1102tools-Monitor and X-Origin-Auth and re-injects monitor only with MONITOR_SECRET", async () => {
  // Helper unit checks.
  assert.equal(isAuthenticatedMonitor(new Headers({"X-1102tools-Monitor": "1"}), {}), false);
  assert.equal(isAuthenticatedMonitor(new Headers({"X-1102tools-Monitor": "1", "X-1102tools-Monitor-Secret": "wrong"}), {MONITOR_SECRET: "good"}), false);
  assert.equal(isAuthenticatedMonitor(new Headers({"X-1102tools-Monitor": "1", "X-1102tools-Monitor-Secret": "good"}), {MONITOR_SECRET: "good"}), true);

  const h = new Headers({"X-1102tools-Monitor": "1", "X-1102tools-Monitor-Secret": "wrong", "X-Origin-Auth": "spoofed", "Accept": "application/json"});
  sanitizeForwardHeaders(h, {MONITOR_SECRET: "good"});
  assert.equal(h.get("X-1102tools-Monitor"), null);
  assert.equal(h.get("X-1102tools-Monitor-Secret"), null);
  assert.equal(h.get("X-Origin-Auth"), null);
  assert.equal(h.get("Accept"), "application/json");

  // Spoofed headers are stripped before both origin AND container fallback.
  const spoofedMock = withFetch(() => json({result: "origin"}));
  try {
    const reqHeaders = new Headers({"X-1102tools-Monitor": "1", "X-1102tools-Monitor-Secret": "bad", "X-Origin-Auth": "spoof"});
    await originFirst({...ORIGIN, MONITOR_SECRET: "real-mon"}, "/mcp", {method: "POST", headers: reqHeaders, body: null}, async () => json({}));
    assert.equal(spoofedMock.calls[0].headers.get("X-1102tools-Monitor"), null);
    assert.equal(spoofedMock.calls[0].headers.get("X-1102tools-Monitor-Secret"), null);
    assert.equal(spoofedMock.calls[0].headers.get("X-Origin-Auth"), "s3cret");
    // Also stripped from init.headers so container fallback never sees spoofed headers.
    assert.equal(reqHeaders.get("X-1102tools-Monitor"), null);
    assert.equal(reqHeaders.get("X-Origin-Auth"), null);
  } finally {
    spoofedMock.restore();
  }

  // Authenticated monitor request re-injects X-1102tools-Monitor: 1 (without leaking secret).
  const authedMock = withFetch(() => json({result: "origin"}));
  try {
    const reqHeaders = new Headers({"X-1102tools-Monitor": "1", "X-1102tools-Monitor-Secret": "real-mon"});
    await originFirst({...ORIGIN, MONITOR_SECRET: "real-mon"}, "/mcp", {method: "POST", headers: reqHeaders, body: null}, async () => json({}));
    assert.equal(authedMock.calls[0].headers.get("X-1102tools-Monitor"), "1");
    assert.equal(authedMock.calls[0].headers.get("X-1102tools-Monitor-Secret"), null);
  } finally {
    authedMock.restore();
  }
});

test("SHR-7: originFirst fails closed on /mcp when RELEASE_SHA is set and X-1102tools-Release is missing", async () => {
  const missingMock = withFetch(() => new Response(
    JSON.stringify({jsonrpc: "2.0", id: 1, result: {}}),
    {status: 200, headers: {"Content-Type": "application/json"}},
  ));
  try {
    let containerCalls = 0;
    const res = await originFirst(
      {ORIGIN_URL: "https://origin-release-missing.example", ORIGIN_SECRET: "sec", RELEASE_SHA: "expected-sha"},
      "/mcp",
      {method: "POST", headers: new Headers(), body: new TextEncoder().encode("{}").buffer as ArrayBuffer},
      async () => { containerCalls++; return Response.json({jsonrpc: "2.0", id: 1, result: {from: "container"}}); },
    );
    assert.equal(containerCalls, 1);
    assert.equal(res.headers.get("X-1102tools-Backend"), "container");
  } finally {
    missingMock.restore();
  }

  const matchingMock = withFetch(() => new Response(
    JSON.stringify({jsonrpc: "2.0", id: 1, result: {from: "origin"}}),
    {status: 200, headers: {"Content-Type": "application/json", "X-1102tools-Release": "expected-sha"}},
  ));
  try {
    const res = await originFirst(
      {ORIGIN_URL: "https://origin-release-match.example", ORIGIN_SECRET: "sec", RELEASE_SHA: "expected-sha"},
      "/mcp",
      {method: "POST", headers: new Headers(), body: new TextEncoder().encode("{}").buffer as ArrayBuffer},
      async () => assert.fail("container should not be called when release matches"),
    );
    assert.equal(res.headers.get("X-1102tools-Backend"), "origin");
  } finally {
    matchingMock.restore();
  }
});

test("over the limit, a call waits in line for its turn instead of being refused", () => {
  const line = new PacedCounter();
  const t0 = 1_000_000;
  // The first 20 run at once.
  for (let i = 0; i < 20; i++) assert.equal(line.take("k", 20, 30_000, t0), 0);
  // Then one every 3 seconds, up to a 30-second wait.
  for (let i = 1; i <= 10; i++) assert.equal(line.take("k", 20, 30_000, t0), i * 3_000);
  // A turn more than 30 seconds out is refused, and a refusal takes no turn.
  assert.equal(line.take("k", 20, 30_000, t0), -1);
  assert.equal(line.take("k", 20, 30_000, t0), -1);
  // Turns free up as time passes; other keys have their own line.
  assert.equal(line.take("k", 20, 30_000, t0 + 3_000), 30_000);
  assert.equal(line.take("other", 20, 30_000, t0), 0);
  // After a quiet minute the full burst is available again.
  for (let i = 0; i < 20; i++) assert.equal(line.take("k", 20, 30_000, t0 + 200_000), 0);
});

test("the RateCounter object hands out a wait when asked, and refuses only past it", async () => {
  const counter = new RateCounter();
  const hit = () => counter.fetch(new Request("https://rate-counter/hit", {method: "POST", body: JSON.stringify({key: "w", limit: 60, wait: 2_000})}));
  for (let i = 0; i < 60; i++) assert.equal((await hit()).headers.get(WAIT_HEADER), null);
  const first = await hit();
  assert.equal(first.status, 204);
  assert.ok(Number(first.headers.get(WAIT_HEADER)) > 0);
  await hit();
  assert.equal((await hit()).status, 429, "a turn more than 2 seconds out is refused");
});

test("exactCount holds the call for the wait the counter gives, then lets it run", async () => {
  const ns: CounterNamespace = {
    idFromName: (name: string) => name,
    get: () => ({fetch: async (_url: string, init?: RequestInit) => {
      assert.equal(JSON.parse(String(init?.body)).wait, 5_000);
      return new Response(null, {status: 204, headers: {[WAIT_HEADER]: "40"}});
    }}),
  };
  const original = console.log;
  const logged: string[] = [];
  console.log = (line: string) => { logged.push(line); };
  try {
    const started = Date.now();
    assert.equal(await exactCount(ns, "a".repeat(64), 20, 5_000), true);
    assert.ok(Date.now() - started >= 35);
  } finally {
    console.log = original;
  }
  assert.deepEqual(JSON.parse(logged[0]), {event: "waited_in_line", wall: "person", ms: 40});
});


// --- request IDs, release precheck, header deadline, edge provenance ---------

const toolBody = (name = "search", args: Record<string, unknown> = {}) =>
  new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}})).buffer as ArrayBuffer;

test("originFirst mints a request ID, sends it to the origin and the fallback, and returns it; a client's is ignored", async () => {
  const mock = withFetch(() => new Response(JSON.stringify({result: "origin"}), {headers: {"Content-Type": "application/json", "X-1102tools-Release": "r1"}}));
  try {
    const headers = containerHeaders();
    headers.set(REQUEST_ID_HEADER, "0000000000000000client");
    const response = await originFirst({...ORIGIN, RELEASE_SHA: "r1"}, "/mcp", {method: "POST", headers, body: toolBody()}, async () => assert.fail("container used"));
    const rid = response.headers.get(REQUEST_ID_HEADER)!;
    assert.match(rid, /^[0-9a-f]{24}$/);
    assert.equal(mock.calls[0].headers.get(REQUEST_ID_HEADER), rid);
    assert.equal(headers.get(REQUEST_ID_HEADER), rid);  // the container-bound headers carry it too
    assert.ok(Number(response.headers.get("X-1102tools-Origin-Ms")) >= 0);
  } finally {
    mock.restore();
  }
  const down = withFetch(() => { throw new TypeError("network"); });
  try {
    let seen: string | null = null;
    const headers = containerHeaders();
    const response = await originFirst(ORIGIN, "/mcp", {method: "POST", headers, body: toolBody()}, async () => { seen = headers.get(REQUEST_ID_HEADER); return json({}); },
      {}, {fallback: "pass-through"});
    assert.equal(response.headers.get("X-1102tools-Backend"), "pass-through");
    assert.equal(response.headers.get(REQUEST_ID_HEADER), seen);
  } finally {
    down.restore();
  }
});

test("originFirst decides a known release mismatch before sending, and rechecks /health after the window", async () => {
  let release = "old";
  const mock = withFetch(url => url.endsWith("/health")
    ? json({status: "ok", release_sha: release})
    : new Response(JSON.stringify({result: "origin"}), {headers: {"Content-Type": "application/json", "X-1102tools-Release": release}}));
  try {
    let now = 1_000_000;
    const env = {...ORIGIN, RELEASE_SHA: "new"};
    const opts = {now: () => now, releaseRecheckMs: 15_000};
    const send = () => originFirst(env, "/mcp", {method: "POST", headers: containerHeaders(), body: toolBody()}, async () => json({result: "container"}), {}, opts);
    assert.equal((await send()).headers.get("X-1102tools-Backend"), "container");
    assert.equal(mock.calls.length, 1);  // sent once and discarded
    now += 5_000;
    assert.equal((await send()).headers.get("X-1102tools-Backend"), "container");
    assert.equal(mock.calls.length, 1);  // not sent again: decided from what was seen
    release = "new";
    now += 11_000;
    const r = await send();  // window over: /health is asked, then the call goes to the origin
    assert.equal(r.headers.get("X-1102tools-Backend"), "origin");
    assert.deepEqual(mock.calls.map(c => new URL(c.url).pathname), ["/mcp", "/health", "/mcp"]);
  } finally {
    mock.restore();
  }
});

test("originFirst gives non-tool calls a short header deadline and tool calls the full one", async () => {
  const mock = withFetch((_url, fetchInit) => new Promise<Response>((_resolve, reject) => {
    fetchInit.signal?.addEventListener("abort", () => reject(fetchInit.signal?.reason));
  }));
  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  try {
    const started = Date.now();
    const r = await originFirst(ORIGIN, "/mcp", init(), async () => json({}), {}, {deadlineMs: 2_000, headerDeadlineMs: 20});
    assert.equal(r.headers.get("X-1102tools-Backend"), "container");
    assert.ok(Date.now() - started < 1_000);
    assert.equal(JSON.parse(lines.at(-1)!).reason, "origin_header_timeout");
    resetOriginProbes();
    const t0 = Date.now();
    await originFirst(ORIGIN, "/mcp", {method: "POST", headers: containerHeaders(), body: toolBody()}, async () => json({}), {}, {deadlineMs: 150, headerDeadlineMs: 20});
    assert.ok(Date.now() - t0 >= 140);  // a tool call waits out the full deadline
    assert.equal(JSON.parse(lines.at(-1)!).reason, "origin_timeout");
  } finally {
    console.log = original;
    mock.restore();
  }
});

test("withEdgeCache keeps provenance with the entry, skips empty answers and keeps fallback answers briefly", async () => {
  const store = new Map<string, Response>();
  const cache = {
    async match(req: Request) { return store.get(req.url)?.clone(); },
    async put(req: Request, res: Response) { store.set(req.url, res.clone()); },
  };
  const answer = (text: string, headers: Record<string, string> = {}) => async () => new Response(
    JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text}]}}),
    {headers: {"Content-Type": "application/json", ...headers}});
  const found = JSON.stringify({results: [{id: 1}], total: 1});

  await withEdgeCache(toolBody("a"), {service: "t", ttl: 600, cache},
    answer(found, {"X-1102tools-Answer": "copy", "X-1102tools-Release": "r1", "X-1102tools-Backend": "origin"}));
  const hit = await withEdgeCache(toolBody("a"), {service: "t", ttl: 600, cache}, async () => assert.fail("not cached"));
  assert.equal(hit.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(hit.headers.get("X-1102tools-Answer"), "copy");
  assert.equal(hit.headers.get("X-1102tools-Release"), "r1");
  assert.equal(hit.headers.get("X-1102tools-Cached-From"), "origin");

  let calls = 0;
  for (let i = 0; i < 2; i++) {
    const r = await withEdgeCache(toolBody("b"), {service: "t", ttl: 600, cache}, async () => { calls++; return answer(JSON.stringify({results: [], total: 0}))(); });
    assert.equal(r.headers.get("X-1102tools-Cache"), "miss");
  }
  assert.equal(calls, 2);

  await withEdgeCache(toolBody("c"), {service: "t", ttl: 600, cache}, answer(found, {"X-1102tools-Backend": "pass-through"}));
  await withEdgeCache(toolBody("d"), {service: "t", ttl: 600, cache}, answer(found, {"X-1102tools-Backend": "origin", "X-1102tools-Edge-Ttl": "30"}));
  const ttls = [...store.values()].map(r => r.headers.get("Cache-Control"));
  assert.deepEqual(ttls, ["public, max-age=600", `public, max-age=${FALLBACK_EDGE_TTL}`, "public, max-age=30"]);
});

test("logToolCall logs the request ID, origin timing and origin cache, and mints an ID for an edge hit", async () => {
  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  try {
    const forwarded = new Response("{}", {headers: {[REQUEST_ID_HEADER]: "abcdef0123456789abcdef01", "X-1102tools-Origin-Ms": "41",
      "X-1102tools-Server-Ms": "37", "X-1102tools-Origin-Cache": "hit", "X-1102tools-Backend": "origin"}});
    const out = await logToolCall("usaspending", toolBody(), forwarded, Date.now(), "Claude-User");
    assert.equal(out.headers.get(REQUEST_ID_HEADER), "abcdef0123456789abcdef01");
    const line = JSON.parse(lines[0]);
    assert.equal(line.rid, "abcdef0123456789abcdef01");
    assert.equal(line.origin_ms, 41);
    assert.equal(line.server_ms, 37);
    assert.equal(line.origin_cache, "hit");
    const hit = await logToolCall("usaspending", toolBody(), new Response("{}", {headers: {"X-1102tools-Cache": "hit", "X-1102tools-Cached-From": "origin"}}), Date.now(), "Claude-User");
    const rid = hit.headers.get(REQUEST_ID_HEADER)!;
    assert.match(rid, /^[0-9a-f]{24}$/);
    assert.equal(JSON.parse(lines[1]).rid, rid);
    assert.equal(JSON.parse(lines[1]).cached_from, "origin");
  } finally {
    console.log = original;
  }
});

// --- Release lag, handshake at the edge, freshness ---------------------------------

const rpcBody = (message: Record<string, unknown>) =>
  new TextEncoder().encode(JSON.stringify(message)).buffer as ArrayBuffer;
const mcpHeaders = (extra: Record<string, string> = {}) => new Headers({
  "Content-Type": "application/json", "Accept": "application/json, text/event-stream", ...extra,
});
const INIT_PARAMS = {protocolVersion: "2025-11-25", capabilities: {}, clientInfo: {name: "claude-ai", version: "0.1.0"}};
const originAnswer = (release: string, body: unknown, extra: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), {headers: {"Content-Type": "application/json", "X-1102tools-Release": release, ...extra}});

test("originReleaseFit accepts this release and the previous one only", () => {
  const env = {RELEASE_SHA: "new", PREVIOUS_RELEASE_SHA: "old"};
  assert.equal(originReleaseFit(env, "new"), "current");
  assert.equal(originReleaseFit(env, "old"), "previous");
  assert.equal(originReleaseFit(env, "older"), null);
  assert.equal(originReleaseFit(env, null), null);
  assert.equal(originReleaseFit({RELEASE_SHA: "new"}, "old"), null);
  assert.equal(originReleaseFit({RELEASE_SHA: "new", PREVIOUS_RELEASE_SHA: ""}, ""), null);
  assert.equal(originReleaseFit({}, "anything"), "current");
});

test("an Origin still on the previous release keeps serving, marked and briefly cached; an older one does not", async () => {
  let release = "old";
  const mock = withFetch(url => url.endsWith("/health")
    ? json({status: "ok", release_sha: release})
    : originAnswer(release, {jsonrpc: "2.0", id: 1, result: {content: []}}, {"X-1102tools-Edge-Ttl": "600"}));
  try {
    const env = {...ORIGIN, RELEASE_SHA: "new", PREVIOUS_RELEASE_SHA: "old", WORKER_SHA: "wsha"};
    const call = () => originFirst(env, "/mcp", {method: "POST", headers: containerHeaders(), body: toolBody()},
      async () => json({result: "fallback"}), {}, {fallback: "pass-through"});
    const r = await call();
    assert.equal(r.headers.get("X-1102tools-Backend"), "origin");
    assert.equal(r.headers.get("X-1102tools-Origin-Release"), "previous");
    assert.equal(r.headers.get("X-1102tools-Edge-Ttl"), String(FALLBACK_EDGE_TTL));
    const health = await originFirst(env, "/health", {method: "GET", headers: containerHeaders(), body: null}, async () => assert.fail("fallback used"));
    assert.equal(health.headers.get("X-1102tools-Backend"), "origin");
    assert.deepEqual(await health.json(), {status: "ok", release_sha: "old", worker_release_sha: "new",
      worker_previous_release_sha: "old", worker_sha: "wsha", origin_release: "previous"});
    release = "new";
    const current = await call();
    assert.equal(current.headers.get("X-1102tools-Origin-Release"), null);
    assert.equal(current.headers.get("X-1102tools-Edge-Ttl"), "600");
    release = "older";
    resetOriginProbes();
    assert.equal((await call()).headers.get("X-1102tools-Backend"), "pass-through");
  } finally {
    mock.restore();
  }
});

test("tool_call lines record origin_release; a release mismatch logs how long it has lasted", async () => {
  let release = "old";
  const mock = withFetch(url => url.endsWith("/health")
    ? json({status: "ok", release_sha: release})
    : originAnswer(release, {jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "{\"a\":1}"}]}}));
  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  try {
    let now = Date.parse("2026-12-19T06:00:00Z");
    const env = {...ORIGIN, RELEASE_SHA: "new", PREVIOUS_RELEASE_SHA: "old"};
    const call = async () => {
      const body = toolBody();
      const r = await originFirst(env, "/mcp", {method: "POST", headers: containerHeaders(), body},
        async () => json({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "{\"a\":1}"}]}}), {},
        {now: () => now, fallback: "pass-through", releaseRecheckMs: 0});
      await logToolCall("acquisition-gov", body, r, Date.now(), "Claude-User");
    };
    const records = () => lines.map(l => JSON.parse(l));
    const last = (event: string) => records().filter(r => r.event === event).at(-1);

    await call();
    assert.equal(last("tool_call").origin_release, "previous");
    release = "new";
    await call();
    assert.equal(last("tool_call").origin_release, "current");
    assert.equal(records().filter(r => r.event === "release_mismatch").length, 0);

    // The Origin moves to a release the Worker does not accept: every fallback says so.
    release = "newer";
    await call();
    assert.equal(last("tool_call").origin_release, "mismatch");
    assert.equal(last("tool_call").backend, "pass-through");
    assert.deepEqual(last("release_mismatch"), {event: "release_mismatch", rid: last("tool_call").rid,
      origin_release_sha: "newer", worker_release_sha: "new", worker_previous_release_sha: "old",
      since: "2026-12-19T06:00:00.000Z", mismatch_ms: 0});
    now += 150_000;
    await call();
    assert.equal(last("release_mismatch").mismatch_ms, 150_000);
    assert.equal(last("release_mismatch").since, "2026-12-19T06:00:00.000Z");

    // Back on an accepted release: the clock resets.
    release = "new";
    await call();
    assert.equal(last("tool_call").origin_release, "current");
    release = "newer";
    now += 1_000;
    await call();
    assert.equal(last("release_mismatch").mismatch_ms, 0);
  } finally {
    console.log = original;
    mock.restore();
  }
});

test("a fallback /health says why the Origin was not used and which release it runs", async () => {
  const mock = withFetch(() => json({status: "ok", release_sha: "older"}));
  try {
    const env = {...ORIGIN, RELEASE_SHA: "new", PREVIOUS_RELEASE_SHA: "old", WORKER_SHA: "wsha"};
    const r = await originFirst(env, "/health", {method: "GET", headers: containerHeaders(), body: null},
      async () => json({status: "error", reason: "origin_down", release_sha: "new"}, 503), {}, {fallback: "pass-through"});
    assert.equal(r.status, 503);
    assert.equal(r.headers.get("X-1102tools-Backend"), "pass-through");
    assert.deepEqual(await r.json(), {status: "error", reason: "origin_down", release_sha: "new", worker_release_sha: "new",
      worker_previous_release_sha: "old", worker_sha: "wsha", origin: {reason: "release_mismatch", release_sha: "older"}});
  } finally {
    mock.restore();
  }
  const down = withFetch(() => { throw new TypeError("network"); });
  try {
    const r = await originFirst({...ORIGIN, RELEASE_SHA: "new"}, "/health", {method: "GET", headers: containerHeaders(), body: null},
      async () => json({status: "ok", release_sha: "new"}));
    assert.deepEqual(await r.json(), {status: "ok", release_sha: "new", worker_release_sha: "new", origin: {reason: "origin_unreachable"}});
  } finally {
    down.restore();
  }
});

test("handshake notifications are accepted at the edge; anything a server would refuse still goes to it", async () => {
  const mock = withFetch(() => new Response(null, {status: 202}));
  try {
    const env = ORIGIN;
    let fallbacks = 0;
    const send = (headers: Headers, message: Record<string, unknown>) =>
      originFirst(env, "/mcp", {method: "POST", headers, body: rpcBody(message)}, async () => { fallbacks++; return new Response(null, {status: 202}); });
    for (const headers of [mcpHeaders(), mcpHeaders({"MCP-Protocol-Version": "2025-06-18"}), mcpHeaders({"Accept": "*/*", "Content-Type": "application/json; charset=utf-8"})]) {
      for (const message of [{jsonrpc: "2.0", method: "notifications/initialized"},
        {jsonrpc: "2.0", method: "notifications/cancelled", params: {requestId: 3, reason: "x"}}]) {
        const r = await send(headers, message);
        assert.equal(r.status, 202);
        assert.equal(await r.text(), "");
        assert.equal(r.headers.get("X-1102tools-Backend"), "edge");
        assert.ok(r.headers.get(REQUEST_ID_HEADER));
      }
    }
    assert.equal(mock.calls.length, 0);
    assert.equal(fallbacks, 0);
    // The 2026-07-28 surface and unknown versions reject notifications; malformed
    // ones, SSE-only Accept and non-JSON bodies get the server's own error.
    const forwarded: Array<[Headers, Record<string, unknown>]> = [
      [mcpHeaders({"MCP-Protocol-Version": "2026-07-28"}), {jsonrpc: "2.0", method: "notifications/initialized"}],
      [mcpHeaders({"MCP-Protocol-Version": "1999-01-01"}), {jsonrpc: "2.0", method: "notifications/initialized"}],
      [mcpHeaders(), {jsonrpc: "2.0", method: "notifications/initialized", params: [1]}],
      [mcpHeaders(), {jsonrpc: "1.0", method: "notifications/initialized"}],
      [mcpHeaders(), {jsonrpc: "2.0", id: null, method: "notifications/initialized"}],
      [mcpHeaders({"Accept": "text/event-stream"}), {jsonrpc: "2.0", method: "notifications/initialized"}],
      [mcpHeaders({"Content-Type": "text/plain"}), {jsonrpc: "2.0", method: "notifications/initialized"}],
      // ping without an id is malformed; on 2026-07-28 it is the server's to answer.
      [mcpHeaders(), {jsonrpc: "2.0", method: "ping"}],
      [mcpHeaders({"MCP-Protocol-Version": "2026-07-28"}), {jsonrpc: "2.0", id: 1, method: "ping"}],
    ];
    for (const [headers, message] of forwarded) await send(headers, message);
    assert.equal(mock.calls.length, forwarded.length);
    // ping on the handshake versions is answered here, with the caller's id.
    for (const id of [7, "p-1"]) {
      const r = await send(mcpHeaders({"MCP-Protocol-Version": "2025-06-18"}), {jsonrpc: "2.0", id, method: "ping"});
      assert.equal(r.status, 200);
      assert.equal(r.headers.get("X-1102tools-Backend"), "edge");
      assert.deepEqual(await r.json(), {jsonrpc: "2.0", id, result: {}});
    }
    assert.equal(mock.calls.length, forwarded.length);
    assert.equal(fallbacks, 0);
  } finally {
    mock.restore();
  }
});

test("initialize and tools/list answers on this release are replayed from the edge cache with the caller's id", async () => {
  let release = "new";
  const tools = {tools: [{name: "search", inputSchema: {type: "object"}}]};
  const mock = withFetch((_url, fetchInit) => {
    const message = JSON.parse(new TextDecoder().decode(fetchInit.body as ArrayBuffer));
    if (message.params?.clientInfo?.name === "broken") return originAnswer(release, {jsonrpc: "2.0", id: message.id, error: {code: -32602, message: "bad"}});
    const result = message.method === "initialize"
      ? {capabilities: {tools: {listChanged: false}}, protocolVersion: message.params.protocolVersion, serverInfo: {name: "x", version: "1.0.0"}}
      : tools;
    return originAnswer(release, {jsonrpc: "2.0", id: message.id, result});
  });
  try {
    let now = 1_000_000;
    const env = {...ORIGIN, RELEASE_SHA: "new", PREVIOUS_RELEASE_SHA: "old"};
    const send = (message: Record<string, unknown>, headers = mcpHeaders(), e: typeof env = env) =>
      originFirst(e, "/mcp", {method: "POST", headers, body: rpcBody(message)}, async () => json({result: "container"}), {}, {now: () => now});
    const first = await send({jsonrpc: "2.0", id: 1, method: "initialize", params: INIT_PARAMS});
    assert.equal(first.headers.get("X-1102tools-Backend"), "origin");
    assert.equal((await first.json()).result.protocolVersion, "2025-11-25");
    const again = await send({jsonrpc: "2.0", id: "abc", method: "initialize", params: INIT_PARAMS});
    assert.equal(again.headers.get("X-1102tools-Backend"), "edge-cache");
    assert.equal(again.headers.get("X-1102tools-Release"), "new");
    assert.deepEqual(await again.json(), {jsonrpc: "2.0", id: "abc",
      result: {capabilities: {tools: {listChanged: false}}, protocolVersion: "2025-11-25", serverInfo: {name: "x", version: "1.0.0"}}});
    assert.equal(mock.calls.length, 1);

    // clientInfo is left out of the key: another app shares the entry.
    const otherApp = await send({jsonrpc: "2.0", id: 99, method: "initialize", params: {...INIT_PARAMS, clientInfo: {name: "chatgpt", version: "9"}}});
    assert.equal(otherApp.headers.get("X-1102tools-Backend"), "edge-cache");
    assert.equal((await otherApp.json()).id, 99);
    assert.equal(mock.calls.length, 1);

    // What the answer depends on makes its own entry: protocol version (params and header), Accept, release.
    await send({jsonrpc: "2.0", id: 2, method: "initialize", params: {...INIT_PARAMS, protocolVersion: "2025-06-18"}});
    await send({jsonrpc: "2.0", id: 3, method: "initialize", params: INIT_PARAMS}, mcpHeaders({"Accept": "application/json"}));
    await send({jsonrpc: "2.0", id: 4, method: "tools/list"}, mcpHeaders({"MCP-Protocol-Version": "2025-11-25"}));
    await send({jsonrpc: "2.0", id: 5, method: "tools/list"});
    assert.equal(mock.calls.length, 5);
    // Another Worker release never reuses this one's entries (here the Origin is known to be on "new": fallback).
    const other = await send({jsonrpc: "2.0", id: 6, method: "initialize", params: INIT_PARAMS}, mcpHeaders(), {...env, RELEASE_SHA: "newer"});
    assert.equal(other.headers.get("X-1102tools-Backend"), "container");
    const list = await send({jsonrpc: "2.0", id: 7, method: "tools/list"}, mcpHeaders({"MCP-Protocol-Version": "2025-11-25"}));
    assert.equal(list.headers.get("X-1102tools-Backend"), "edge-cache");
    assert.deepEqual(await list.json(), {jsonrpc: "2.0", id: 7, result: tools});
    assert.equal(mock.calls.length, 5);

    // Errors are never kept.
    for (const id of [8, 9]) await send({jsonrpc: "2.0", id, method: "initialize", params: {...INIT_PARAMS, protocolVersion: "2025-03-26", clientInfo: {name: "broken", version: "1"}}});
    assert.equal(mock.calls.length, 7);

    // Entries end after HANDSHAKE_TTL_MS.
    now += HANDSHAKE_TTL_MS;
    assert.equal((await send({jsonrpc: "2.0", id: 10, method: "initialize", params: INIT_PARAMS})).headers.get("X-1102tools-Backend"), "origin");
    assert.equal(mock.calls.length, 8);

    // An answer from the previous release is served but not kept.
    resetOriginProbes();
    release = "old";
    for (const id of [11, 12]) {
      const r = await send({jsonrpc: "2.0", id, method: "initialize", params: INIT_PARAMS});
      assert.equal(r.headers.get("X-1102tools-Origin-Release"), "previous");
    }
    assert.equal(mock.calls.length, 10);
  } finally {
    mock.restore();
  }
});

test("handshake answers from a fallback are never kept, and an unreleased Worker keeps none", async () => {
  const mock = withFetch(() => { throw new TypeError("network"); });
  try {
    let containerCalls = 0;
    const container = async () => { containerCalls++; return json({jsonrpc: "2.0", id: 1, result: {tools: []}}); };
    for (let i = 0; i < 2; i++) {
      resetOriginProbes();
      await originFirst({...ORIGIN, RELEASE_SHA: "new"}, "/mcp", {method: "POST", headers: mcpHeaders(), body: rpcBody({jsonrpc: "2.0", id: 1, method: "tools/list"})}, container);
    }
    assert.equal(containerCalls, 2);
  } finally {
    mock.restore();
  }
  const ok = withFetch(() => originAnswer("development", {jsonrpc: "2.0", id: 1, result: {tools: []}}));
  try {
    for (let i = 0; i < 2; i++) {
      await originFirst(ORIGIN, "/mcp", {method: "POST", headers: mcpHeaders(), body: rpcBody({jsonrpc: "2.0", id: 1, method: "tools/list"})}, async () => assert.fail("container used"));
    }
    assert.equal(ok.calls.length, 2);
  } finally {
    ok.restore();
  }
});

test("withEdgeCache caps freshness tools and treats X-1102tools-Edge-Ttl as an upper bound, 0 keeping nothing", async () => {
  const store = new Map<string, Response>();
  const cache = {
    async match(req: Request) { return store.get(req.url)?.clone(); },
    async put(req: Request, res: Response) { store.set(req.url, res.clone()); },
  };
  const answer = (headers: Record<string, string> = {}) => async () => new Response(
    JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: JSON.stringify({results: [{id: 1}], total: 1})}]}}),
    {headers: {"Content-Type": "application/json", "X-1102tools-Backend": "origin", ...headers}});
  const ttl = {get_data_status: 3600, awards_last_updated: 3600, get_latest_date: 3600, detect_latest_year: 3600, get_access_status: 900, search: 3600};
  const put = async (name: string, headers: Record<string, string> = {}) => {
    store.clear();
    await withEdgeCache(toolBody(name), {service: "t", ttl, cache}, answer(headers));
    return [...store.values()].map(r => r.headers.get("Cache-Control"));
  };
  for (const name of ["get_data_status", "awards_last_updated", "get_latest_date", "detect_latest_year", "get_access_status"]) {
    assert.deepEqual(await put(name), [`public, max-age=${FRESHNESS_EDGE_TTL}`], name);
  }
  assert.deepEqual(await put("search"), ["public, max-age=3600"]);
  assert.deepEqual(await put("search", {"X-1102tools-Edge-Ttl": "120"}), ["public, max-age=120"]);
  assert.deepEqual(await put("search", {"X-1102tools-Edge-Ttl": "86400"}), ["public, max-age=3600"]);
  assert.deepEqual(await put("get_data_status", {"X-1102tools-Edge-Ttl": "30"}), ["public, max-age=30"]);
  assert.deepEqual(await put("search", {"X-1102tools-Edge-Ttl": "0"}), []);
  assert.deepEqual(await put("search", {"X-1102tools-Edge-Ttl": "0.5"}), []);
  assert.deepEqual(await put("search", {"X-1102tools-Edge-Ttl": "junk"}), ["public, max-age=3600"]);
  assert.deepEqual(await put("search", {"X-1102tools-Edge-Ttl": ""}), ["public, max-age=3600"]);
});

// --- Handshake in the edge cache, data versions, MemoryCache ---------------------------------

/** A Cache-API-shaped store like caches.default: keeps what is put, honors nothing else. */
function recordingCache() {
  const store = new Map<string, {text: string; headers: [string, string][]}>();
  const cache: EdgeAnswerCache = {
    async match(key: Request) {
      const entry = store.get(key.url);
      return entry ? new Response(entry.text, {headers: entry.headers}) : undefined;
    },
    async put(key: Request, response: Response) {
      store.set(key.url, {text: await response.text(), headers: [...response.headers]});
    },
  };
  return {cache, store};
}

function captureLog() {
  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  return {lines, restore: () => { console.log = original; }};
}

test("handshake answers are kept in the shared edge cache by release, method, version and cursor only", async () => {
  resetOriginProbes();
  const mock = withFetch((_url, fetchInit) => {
    const message = JSON.parse(new TextDecoder().decode(fetchInit.body as ArrayBuffer));
    const result = message.method === "initialize" ? {protocolVersion: message.params.protocolVersion, capabilities: {}, serverInfo: {name: "x", version: "1"}}
      : message.method === "prompts/list" ? {prompts: [{name: "p"}]}
      : message.method === "resources/list" ? {resources: []}
      : {tools: [{name: message.params?.cursor ? "page2" : "page1"}]};
    return originAnswer("new", {jsonrpc: "2.0", id: message.id, result});
  });
  const log = captureLog();
  try {
    const {cache, store} = recordingCache();
    const env = {...ORIGIN, RELEASE_SHA: "new"};
    const send = (message: Record<string, unknown>, headers = mcpHeaders(), e: Record<string, string> = env) =>
      originFirst(e, "/mcp", {method: "POST", headers, body: rpcBody(message)}, async () => json({result: "container"}), {}, {handshakeCache: cache});
    for (const method of ["tools/list", "prompts/list", "resources/list"]) {
      const first = await send({jsonrpc: "2.0", id: 1, method});
      assert.equal(first.headers.get("X-1102tools-Backend"), "origin", method);
      const second = await send({jsonrpc: "2.0", id: `${method}-2`, method});
      assert.equal(second.headers.get("X-1102tools-Backend"), "edge-cache", method);
      assert.equal((await second.json()).id, `${method}-2`);
    }
    assert.equal(mock.calls.length, 3);
    // Entries go to the cache with a lifetime and the release that stored them; never clientInfo.
    assert.equal(store.size, 3);
    for (const [url, entry] of store) {
      assert.match(url, /^https:\/\/handshake\.1102tools\.com\/[0-9a-f]{64}$/);
      const headers = new Headers(entry.headers);
      assert.equal(headers.get("Cache-Control"), `public, max-age=${HANDSHAKE_TTL_MS / 1000}`);
      assert.equal(headers.get("X-1102tools-Release"), "new");
    }
    // The cursor is part of the key.
    const page2 = await send({jsonrpc: "2.0", id: 5, method: "tools/list", params: {cursor: "abc"}});
    assert.equal(page2.headers.get("X-1102tools-Backend"), "origin");
    assert.deepEqual((await page2.json()).result, {tools: [{name: "page2"}]});
    const page2Again = await send({jsonrpc: "2.0", id: 6, method: "tools/list", params: {cursor: "abc"}});
    assert.deepEqual((await page2Again.json()).result, {tools: [{name: "page2"}]});
    assert.equal(mock.calls.length, 4);
    // An initialize the server would reject (no clientInfo) is never answered from the cache.
    await send({jsonrpc: "2.0", id: 7, method: "initialize", params: INIT_PARAMS});
    await send({jsonrpc: "2.0", id: 8, method: "initialize", params: {protocolVersion: "2025-11-25", capabilities: {}}});
    assert.equal(mock.calls.length, 6);
    // An entry from another release in the cache is never served, even under the same key.
    for (const [url, entry] of store) store.set(url, {...entry, headers: entry.headers.map(([k, v]) => [k, k.toLowerCase() === "x-1102tools-release" ? "old" : v] as [string, string])});
    assert.equal((await send({jsonrpc: "2.0", id: 9, method: "tools/list"})).headers.get("X-1102tools-Backend"), "origin");
    // One line per handshake: hit or miss, never the request.
    const events = log.lines.map(line => JSON.parse(line)).filter(line => line.event === "handshake");
    assert.ok(events.some(e => e.handshake === "hit" && e.method === "prompts/list"));
    assert.ok(events.some(e => e.handshake === "miss" && e.method === "initialize"));
    assert.deepEqual(Object.keys(events[0]).sort(), ["event", "handshake", "method"]);
  } finally {
    log.restore();
    mock.restore();
  }
});

test("2026-07-28 tools/list is kept only with a matching Mcp-Method, keyed by its _meta version and capabilities", async () => {
  resetOriginProbes();
  const mock = withFetch((_url, fetchInit) => {
    const message = JSON.parse(new TextDecoder().decode(fetchInit.body as ArrayBuffer));
    return originAnswer("new", {jsonrpc: "2.0", id: message.id, result: {tools: []}});
  });
  try {
    const {cache} = recordingCache();
    const env = {...ORIGIN, RELEASE_SHA: "new"};
    const meta = (caps: Record<string, unknown>) => ({_meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": caps}});
    const modern = (extra: Record<string, string> = {}) => mcpHeaders({"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list", ...extra});
    const send = (params: Record<string, unknown>, headers: Headers) =>
      originFirst(env, "/mcp", {method: "POST", headers, body: rpcBody({jsonrpc: "2.0", id: 1, method: "tools/list", params})}, async () => json({}), {}, {handshakeCache: cache});
    await send(meta({}), modern());
    assert.equal((await send(meta({}), modern())).headers.get("X-1102tools-Backend"), "edge-cache");
    assert.equal(mock.calls.length, 1);
    await send(meta({sampling: {}}), modern());  // other capabilities: own entry
    assert.equal(mock.calls.length, 2);
    // A missing or wrong Mcp-Method header gets the server's -32020 answer, never a replay.
    await send(meta({}), mcpHeaders({"MCP-Protocol-Version": "2026-07-28"}));
    await send(meta({}), modern({"Mcp-Method": "tools/call"}));
    await send({}, modern());
    assert.equal(mock.calls.length, 5);
  } finally {
    mock.restore();
  }
});

test("withEdgeCache does not serve an answer read from a copy older than the newest data version seen", async () => {
  resetDataVersions();
  const {cache, store} = recordingCache();
  let version = "2026-12-18T05:00:00.000Z";
  let originCalls = 0;
  const origin = async () => {
    originCalls++;
    return new Response(JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: JSON.stringify({results: [{v: version}], total: 1})}]}}),
      {headers: {"Content-Type": "application/json", "X-1102tools-Backend": "origin", [DATA_VERSION_HEADER]: version}});
  };
  const call = (name = "search") => withEdgeCache(toolBody(name), {service: "dv", ttl: 3600, cache}, origin);
  await call();
  const hit = await call();
  assert.equal(hit.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(hit.headers.get(DATA_VERSION_HEADER), version);
  assert.equal(originCalls, 1);
  // The colo's record of the newest version is kept in the cache itself.
  assert.equal(store.get("https://answer-cache.dv.1102tools.com/data-version")?.text, version);
  // The nightly swap: the first answer from the new copy (any tool) retires the older entries.
  version = "2026-12-19T05:00:00.000Z";
  await call("other_tool");
  assert.equal(originCalls, 2);
  const fresh = await call();
  assert.equal(fresh.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(originCalls, 3);
  assert.equal((await call()).headers.get("X-1102tools-Cache"), "hit");
  assert.equal(originCalls, 3);
  // Another isolate learns the newest version from the colo's record.
  resetDataVersions();
  store.set("https://answer-cache.dv.1102tools.com/data-version", {text: "2026-12-20T05:00:00.000Z", headers: []});
  assert.equal((await call()).headers.get("X-1102tools-Cache"), "miss");
  // An answer from an older copy (a stand-in) never moves the record back.
  resetDataVersions();
  version = "2026-12-01T00:00:00.000Z";
  await call("third");
  assert.equal(store.get("https://answer-cache.dv.1102tools.com/data-version")?.text, "2026-12-20T05:00:00.000Z");
  // Answers with no data version are served as before.
  resetDataVersions();
  const plain = recordingCache();
  const noVersion = async () => new Response(JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "{\"total\":1,\"results\":[1]}"}]}}),
    {headers: {"Content-Type": "application/json", "X-1102tools-Backend": "origin"}});
  await withEdgeCache(toolBody(), {service: "dv2", ttl: 3600, cache: plain.cache}, noVersion);
  assert.equal((await withEdgeCache(toolBody(), {service: "dv2", ttl: 3600, cache: plain.cache}, noVersion)).headers.get("X-1102tools-Cache"), "hit");
});

test("markOwnCall relabels only a request with the right secret, and always drops the header", () => {
  const env = {OWN_CALLS_SECRET: "s3cret-value"};
  const mk = (h: Record<string, string>) => new Request("https://x.test/mcp", {method: "POST", headers: {"User-Agent": "claude-code/2.1 (cli)", ...h}});
  const good = markOwnCall(mk({"X-1102tools-Own": "s3cret-value"}), env);
  assert.equal(good.headers.get("User-Agent"), "1102tools-own/1");
  assert.equal(good.headers.get("X-1102tools-Own"), null);
  assert.equal(clientApp(good.headers.get("User-Agent")), "1102tools");
  const bad = markOwnCall(mk({"X-1102tools-Own": "wrong"}), env);
  assert.equal(bad.headers.get("User-Agent"), "claude-code/2.1 (cli)");
  assert.equal(bad.headers.get("X-1102tools-Own"), null);
  const unset = markOwnCall(mk({"X-1102tools-Own": "s3cret-value"}), {});
  assert.equal(unset.headers.get("User-Agent"), "claude-code/2.1 (cli)");
  const none = mk({});
  assert.equal(markOwnCall(none, env), none);
});

test("falls back when the Origin's government source blocked the Origin's address (HTTP 403 Access Denied)", async () => {
  const blocked = {jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "Error executing tool autocomplete_naics: HTTP 403: Access Denied"}], isError: true}};
  const mock = withFetch(() => json(blocked));
  try {
    const call = () => ({method: "POST", headers: containerHeaders(),
      body: new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "autocomplete_naics", arguments: {}}})).buffer as ArrayBuffer});
    let containerCalls = 0;
    const send = async () => { containerCalls++; return json({result: "container"}); };
    const first = await originFirst(ORIGIN, "/mcp", call(), send);
    assert.equal(first.headers.get("X-1102tools-Backend"), "container");
    assert.deepEqual(await first.json(), {result: "container"});
    // The breaker opens: the next call skips the blocked Origin.
    assert.equal((await originFirst(ORIGIN, "/mcp", call(), send)).headers.get("X-1102tools-Backend"), "container");
    assert.equal(mock.calls.length, 1);
    assert.equal(containerCalls, 2);
  } finally {
    mock.restore();
  }
});

test("an ordinary tool error from the Origin is still the Origin's answer", async () => {
  const toolError = {jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "No award found for PIID X"}], isError: true}};
  const mock = withFetch(() => json(toolError));
  try {
    const body = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "lookup_piid", arguments: {}}})).buffer as ArrayBuffer;
    const response = await originFirst(ORIGIN, "/mcp", {method: "POST", headers: containerHeaders(), body}, async () => json({result: "container"}));
    assert.equal(response.headers.get("X-1102tools-Backend"), "origin");
    assert.deepEqual(await response.json(), toolError);
  } finally {
    mock.restore();
  }
});

const toolError = (text: string) => JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text}], isError: true}});
const REFUSED = "Error executing tool get_award_detail: The government's USAspending API refused this request right now. "
  + "This is on the government's side; try again in a few minutes, or check usaspending.gov.";

test("upstreamBlocked: a 403 from the government source falls back; a 404, 400 or other refusal never does", () => {
  assert.ok(upstreamBlocked(toolError(REFUSED), 403));
  assert.ok(upstreamBlocked(toolError("anything at all"), 403));
  assert.ok(!upstreamBlocked(toolError("USAspending has no award with that ID."), 404));
  assert.ok(!upstreamBlocked(toolError("USAspending couldn't use this request."), 400));
  // Refused for another reason (a 413, say): the fallback would be refused too.
  assert.ok(!upstreamBlocked(toolError(REFUSED), 413));
  // Without the header (an older release): the refused wording or the older text decides.
  assert.ok(upstreamBlocked(toolError(REFUSED)));
  assert.ok(upstreamBlocked(toolError("Error executing tool autocomplete_naics: HTTP 403: Access Denied")));
  assert.ok(!upstreamBlocked(toolError("USAspending has no award with that ID.")));
  // Never a successful answer.
  assert.ok(!upstreamBlocked(JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: REFUSED}], isError: false}}), 403));
});

test("falls back when the Origin reports a 403 behind a plain-words refusal, and not on a 404", async () => {
  const call = () => ({method: "POST", headers: containerHeaders(),
    body: new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_award_detail", arguments: {}}})).buffer as ArrayBuffer});
  for (const [status, words, backend] of [[403, REFUSED, "container"], [404, "USAspending has no award with that ID.", "origin"]] as const) {
    resetOriginProbes();
    const mock = withFetch(() => new Response(toolError(words), {headers: {"Content-Type": "application/json", [UPSTREAM_STATUS_HEADER]: String(status)}}));
    try {
      const res = await originFirst(ORIGIN, "/mcp", call(), async () => json({result: "container"}));
      assert.equal(res.headers.get("X-1102tools-Backend"), backend, String(status));
    } finally {
      mock.restore();
    }
  }
});

test("callResult takes the upstream status from the header when the words carry no code", () => {
  assert.deepEqual(callResult(toolError(REFUSED), 403), {result: "upstream_error", upstream: 403});
  assert.deepEqual(callResult(toolError(REFUSED)), {result: "upstream_error", upstream: null});
  assert.deepEqual(callResult(toolError("Error executing tool get_award_detail: USAspending has no award with that ID. Find it with search_awards."), 404),
    {result: "not_found", upstream: 404});
  assert.equal(callResult(toolError("Error executing tool get_cfr_content: eCFR has no section 52.999-99 in Title 48 as of 2026-12-17.")).result, "not_found");
  assert.deepEqual(callResult(toolError("Error executing tool x: USAspending couldn't use this request. Check the filters and values, then try again."), 400),
    {result: "bad_input", upstream: 400});
  for (const words of [
    "Error executing tool lookup_piid: lookup_piid doesn't take a setting called 'bogus'. It accepts: piid.",
    "Error executing tool lookup_piid: 'piid' is required.",
    "Error executing tool get_rfo_part: 'part' must be a whole number (got 'fifteen').",
    "Error executing tool get_cfr_content: 'section' must be text (got 5).",
    "Error executing tool get_cfr_content: date='2026-02-30' isn't a real calendar date. Check the month and day.",
    "There's no tool named 'nope' on this server. Check the tool list for the right name.",
  ]) assert.equal(callResult(toolError(words)).result, "bad_input", words);
  assert.deepEqual(callResult(toolError("Error executing tool x: Something went wrong reading eCFR's answer. Try again.")), {result: "tool_error", upstream: null});
});

// ---------- failover pace: calls sent straight to the government while the origin server is down ----------

/** A RATE_COUNTER namespace over real RateCounter objects, recording which object each call reached. */
function counterNamespace() {
  const objects = new Map<string, RateCounter>();
  const reached: string[] = [];
  const namespace = {
    idFromName: (name: string) => name,
    get: (id: unknown) => {
      const name = String(id);
      if (!objects.has(name)) objects.set(name, new RateCounter());
      const object = objects.get(name)!;
      return {fetch: async (input: string, init?: RequestInit) => {
        reached.push(name);
        return object.fetch(new Request(input, init));
      }};
    },
  };
  return {namespace, reached};
}

const failoverBody = (name = "search_awards", id: number | string = 7) =>
  new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id, method: "tools/call", params: {name, arguments: {}}})).buffer as ArrayBuffer;

test("the failover pace lets a burst through, then one call every 60/limit seconds, and refuses past its wait", () => {
  const budget = new FailoverBudget();
  const t0 = 5_000_000;
  // 30 a minute with a burst of 5: five at once, then one every 2 seconds.
  for (let i = 0; i < 5; i++) assert.deepEqual(budget.take("usaspending", 30, 5, 10_000, t0), {waitMs: 0});
  for (let i = 1; i <= 5; i++) assert.deepEqual(budget.take("usaspending", 30, 5, 10_000, t0), {waitMs: i * 2_000});
  assert.deepEqual(budget.take("usaspending", 30, 5, 10_000, t0), {reason: "failover", retryAfter: 60});
  // Each service has its own pace.
  assert.deepEqual(budget.take("ecfr", 60, 10, 10_000, t0), {waitMs: 0});
  // A government cooldown answers every call until it ends.
  budget.cool("ecfr", 120, t0);
  assert.deepEqual(budget.take("ecfr", 60, 10, 10_000, t0 + 1_000), {reason: "source", retryAfter: 119});
  assert.deepEqual(budget.take("ecfr", 60, 10, 10_000, t0 + 121_000), {waitMs: 0});
  // PacedCounter keeps its old behavior (burst = limit) unless a burst is given.
  const line = new PacedCounter();
  for (let i = 0; i < 3; i++) assert.equal(line.take("k", 3, 0, t0), 0);
  assert.equal(line.take("k", 3, 0, t0), -1);
  assert.equal(line.take("b", 3, 0, t0, 1), 0);
  assert.equal(line.take("b", 3, 0, t0, 1), -1);
});

test("the RateCounter object keeps the failover pace and cooldowns for every location together", async () => {
  const counter = new RateCounter();
  const turn = () => counter.fetch(new Request("https://rate-counter/failover", {method: "POST", body: JSON.stringify({key: "ecfr", limit: 1, burst: 1, wait: 10_000})}));
  assert.equal((await turn()).status, 204);
  const over = await turn();
  assert.equal(over.status, 429);
  assert.equal(over.headers.get("X-Failover-Reason"), "failover");
  await counter.fetch(new Request("https://rate-counter/failover-cooldown", {method: "POST", body: JSON.stringify({key: "ecfr", seconds: 90})}));
  const cooling = await turn();
  assert.equal(cooling.headers.get("X-Failover-Reason"), "source");
  assert.equal(cooling.headers.get("Retry-After"), "90");
  assert.equal((await counter.fetch(new Request("https://rate-counter/failover", {method: "POST", body: "{}"}))).status, 400);
  // The per-address tally on the same object is untouched.
  assert.equal((await counter.fetch(new Request("https://rate-counter/hit", {method: "POST", body: JSON.stringify({key: "ecfr", limit: 1})}))).status, 204);
});

test("failoverPace reads FAILOVER_PER_MINUTE and FAILOVER_BURST, falling back to the Worker's defaults", () => {
  const defaults = {perMinute: 30, burst: 5};
  assert.deepEqual(failoverPace({}, "USAspending", "USAspending", defaults), {label: "USAspending", site: "USAspending", perMinute: 30, burst: 5});
  assert.deepEqual(failoverPace({FAILOVER_PER_MINUTE: "45", FAILOVER_BURST: 8}, "eCFR", "eCFR", defaults), {label: "eCFR", site: "eCFR", perMinute: 45, burst: 8});
  // Nonsense keeps the default; a burst never exceeds the minute.
  assert.equal(failoverPace({FAILOVER_PER_MINUTE: "-3"}, "eCFR", "eCFR", defaults).perMinute, 30);
  assert.equal(failoverPace({FAILOVER_PER_MINUTE: "1.5"}, "eCFR", "eCFR", defaults).perMinute, 30);
  assert.equal(failoverPace({FAILOVER_PER_MINUTE: "3"}, "eCFR", "eCFR", defaults).burst, 3);
});

test("failoverTurn counts every caller against one shared object and refuses past the pace", async () => {
  resetFailover();
  const {namespace, reached} = counterNamespace();
  const pace = failoverPace({FAILOVER_PER_MINUTE: "1", FAILOVER_BURST: "1"}, "eCFR", "eCFR", {perMinute: 60, burst: 10});
  assert.equal(await failoverTurn({RATE_COUNTER: namespace}, pace), null);
  // Another isolate (its own memory) reaches the same object, so the count is shared.
  resetFailover();
  assert.deepEqual(await failoverTurn({RATE_COUNTER: namespace}, pace), {reason: "failover", retryAfter: 60});
  assert.deepEqual(reached, ["failover", "failover"]);
});

test("without the shared object, failoverTurn paces this isolate on its own", async () => {
  resetFailover();
  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  try {
    const broken = {idFromName: (n: string) => n, get: () => ({fetch: async () => { throw new Error("unreachable"); }})};
    const pace = failoverPace({}, "Acquisition.gov", "acquisition.gov", {perMinute: 1, burst: 1});
    assert.equal(await failoverTurn({RATE_COUNTER: broken}, pace), null);
    assert.deepEqual(await failoverTurn({}, pace), {reason: "failover", retryAfter: 60});
    assert.deepEqual(JSON.parse(lines[0]), {event: "failover_counter_unavailable", service: "acquisition-gov"});
  } finally {
    console.log = original;
  }
});

test("a 429 or a 403 block from the government starts a cooldown shared through the object", async () => {
  resetFailover();
  const {namespace, reached} = counterNamespace();
  const env = {RATE_COUNTER: namespace};
  const pace = failoverPace({}, "USAspending", "USAspending", {perMinute: 30, burst: 5});
  const pending: Promise<unknown>[] = [];
  const waitUntil = (p: Promise<unknown>) => { pending.push(p); };
  assert.equal(noteFailoverPushback(env, pace, 200, null, waitUntil), 0);
  assert.equal(noteFailoverPushback(env, pace, 404, null, waitUntil), 0);
  assert.equal(noteFailoverPushback(env, pace, 429, null, waitUntil), FAILOVER_COOLDOWN_SECONDS);
  assert.equal(noteFailoverPushback(env, pace, 429, "99999", waitUntil), FAILOVER_MAX_COOLDOWN_SECONDS);
  assert.equal(noteFailoverPushback(env, pace, 403, null, waitUntil), FAILOVER_BLOCK_SECONDS);
  await Promise.all(pending);
  // This isolate answers from memory, without a round trip.
  const before = reached.length;
  const local = await failoverTurn(env, pace);
  assert.equal(local?.reason, "source");
  assert.equal(reached.length, before);
  // Another isolate learns it from the shared object.
  resetFailover();
  const shared = await failoverTurn(env, pace);
  assert.equal(shared?.reason, "source");
  assert.ok(shared!.retryAfter > FAILOVER_BLOCK_SECONDS && shared!.retryAfter <= FAILOVER_MAX_COOLDOWN_SECONDS);
  resetFailover();
});

test("failoverRefused answers in plain words, in the per-minute limits' shape, and names its wall", async () => {
  const pace = failoverPace({}, "USAspending", "USAspending", {perMinute: 30, burst: 5});
  const lines: string[] = [];
  const original = console.log;
  console.log = (line: string) => { lines.push(line); };
  let busy: Response, cooling: Response;
  try {
    busy = failoverRefused(failoverBody(), pace, {reason: "failover", retryAfter: 60}, "Claude-User");
    cooling = failoverRefused(failoverBody(), pace, {reason: "source", retryAfter: 150});
  } finally {
    console.log = original;
  }
  assert.equal(busy.status, 200);
  assert.equal(busy.headers.get(TURNED_AWAY_HEADER), "1");
  assert.equal(busy.headers.get(WALL_HEADER), "failover");
  const answer = await busy.json() as any;
  assert.equal(answer.id, 7);
  assert.equal(answer.result.isError, true);
  assert.equal(answer.result.content[0].text,
    "The hosted USAspending server is undergoing maintenance and is operating at a reduced rate. Try again in about a minute.");
  assert.deepEqual(JSON.parse(lines[0]), {event: "turned_away", service: "usaspending", wall: "failover", tool: "search_awards", client: "claude"});
  assert.equal(lines.length, 1, "a cooldown answer is logged as a tool call, not turned away");
  // A cooldown is the government's doing: logged like other calls, as an upstream error.
  assert.equal(cooling.headers.get(TURNED_AWAY_HEADER), null);
  assert.equal(cooling.headers.get(WALL_HEADER), "source");
  assert.equal(cooling.headers.get("Retry-After"), "150");
  const text = await cooling.text();
  assert.equal(JSON.parse(text).result.content[0].text, "The hosted USAspending server is undergoing maintenance and is operating at a reduced rate. Try again in about 3 minutes.");
  assert.deepEqual(callResult(text, upstreamStatus(cooling.headers)), {result: "upstream_error", upstream: 429});
  // Anything but a tool call gets a JSON-RPC error.
  const list = failoverRefused(new TextEncoder().encode('{"jsonrpc":"2.0","id":1,"method":"tools/list"}').buffer as ArrayBuffer, pace, {reason: "failover", retryAfter: 60});
  assert.equal(list.status, 429);
});

test("failoverFetch takes one turn per call at its first fetch, and watches every answer for pushback", async () => {
  resetFailover();
  const {namespace, reached} = counterNamespace();
  const env = {RATE_COUNTER: namespace};
  const pace = failoverPace({FAILOVER_PER_MINUTE: "2", FAILOVER_BURST: "2"}, "Acquisition.gov", "acquisition.gov", {perMinute: 30, burst: 5});
  const site: string[] = [];
  const upstream = (status = 200) => async (url: string) => { site.push(url); return new Response("<html></html>", {status}); };
  // A call that never fetches costs nothing.
  const idle = failoverFetch(env, pace, undefined, upstream());
  assert.equal(idle.refusal(), null);
  assert.equal(reached.length, 0);
  // A call reading two pages counts once.
  const two = failoverFetch(env, pace, undefined, upstream());
  await two.fetch("https://www.acquisition.gov/a");
  await two.fetch("https://www.acquisition.gov/b");
  assert.equal(reached.filter(name => name === "failover").length, 1);
  // The second call of the minute goes; the third is refused before acquisition.gov sees it.
  await failoverFetch(env, pace, undefined, upstream()).fetch("https://www.acquisition.gov/c");
  const third = failoverFetch(env, pace, undefined, upstream());
  await assert.rejects(third.fetch("https://www.acquisition.gov/d"));
  assert.deepEqual(third.refusal(), {reason: "failover", retryAfter: 60});
  await assert.rejects(third.fetch("https://www.acquisition.gov/e"), "after a refusal, nothing more is fetched");
  assert.deepEqual(site, ["https://www.acquisition.gov/a", "https://www.acquisition.gov/b", "https://www.acquisition.gov/c"]);
  // A 403 block starts the cooldown: the call's next page is not asked for.
  resetFailover();
  const blocked = failoverFetch({}, failoverPace({}, "Acquisition.gov", "acquisition.gov", {perMinute: 30, burst: 5}), undefined, upstream(403));
  assert.equal((await blocked.fetch("https://www.acquisition.gov/f")).status, 403);
  await assert.rejects(blocked.fetch("https://www.acquisition.gov/g"));
  assert.equal(blocked.refusal()?.reason, "source");
  assert.equal(site.length, 4);
  resetFailover();
});

test("originFront paces only the pass-through: the origin server's answers never take a turn", async () => {
  resetFailover();
  const {namespace, reached} = counterNamespace();
  let originUp = true;
  const site: string[] = [];
  const mock = withFetch(async (url) => {
    if (url.startsWith(ORIGIN.ORIGIN_URL)) {
      if (!originUp) throw new TypeError("fetch failed");
      return new Response(JSON.stringify({jsonrpc: "2.0", id: 7, result: {content: [{type: "text", text: "{}"}], isError: false}}),
        {headers: {"Content-Type": "application/json"}});
    }
    return new Response("unexpected", {status: 500});
  });
  type E = typeof ORIGIN & {RATE_COUNTER: typeof namespace; REQUEST_LIMITER: {limit(): Promise<{success: boolean}>}; FAILOVER_PER_MINUTE: string; FAILOVER_BURST: string};
  const front = originFront<E>(
    {service: "acquisition-gov", label: "Acquisition.gov", perMinute: 120, defaultTtl: 0, tools: 5, admission: {}, failover: {site: "acquisition.gov", perMinute: 30, burst: 5}},
    async (_request, env) => {
      // The pass-through reads the site with the fetch it was given.
      const read = (env as unknown as {READ: (url: string) => Promise<Response>}).READ;
      await read("https://www.acquisition.gov/page");
      return new Response(JSON.stringify({jsonrpc: "2.0", id: 7, result: {content: [{type: "text", text: "{}"}], isError: false}}), {headers: {"Content-Type": "application/json"}});
    },
    (env, upstreamFetch) => ({...env, READ: (url: string) => { site.push(url); return upstreamFetch!(url, {}).catch(() => new Response(null, {status: 599})); }}),
  );
  const env: E = {...ORIGIN, RATE_COUNTER: namespace, REQUEST_LIMITER: {limit: async () => ({success: true})}, FAILOVER_PER_MINUTE: "1", FAILOVER_BURST: "1"};
  const post = () => new Request("https://acquisition-gov.1102tools.com/mcp", {method: "POST",
    headers: {"Content-Type": "application/json", Accept: "application/json"}, body: failoverBody("get_rfo_part")});
  try {
    for (let i = 0; i < 3; i++) assert.equal((await front(post(), env)).headers.get("X-1102tools-Backend"), "origin");
    assert.equal(reached.filter(name => name === "failover").length, 0, "no failover round trip while the origin server answers");
    originUp = false;
    resetOriginProbes();
    const first = await front(post(), env);
    assert.equal(first.headers.get("X-1102tools-Backend"), "pass-through");
    assert.equal((await first.json() as any).result.isError, false);
    const second = await front(post(), env);
    assert.equal(second.headers.get(WALL_HEADER), "failover");
    assert.match((await second.json() as any).result.content[0].text, /^The hosted Acquisition\.gov server is undergoing maintenance and is operating at a reduced rate\./);
    // The first pass-through call read the site once; the refused one never did.
    assert.equal(mock.calls.filter(c => c.url === "https://www.acquisition.gov/page").length, 1);
  } finally {
    mock.restore();
    resetFailover();
  }
});

const failed = (words: string) => JSON.stringify({jsonrpc: "2.0", id: 1, result: {isError: true, content: [{type: "text", text: words}]}});
const wrongIn = (words: string) => {
  const body = failed(words);
  const {result} = callResult(body);
  return [result, mistakeIn(body, result)?.mistake ?? null, mistakeIn(body, result)?.setting ?? null];
};

test("SETTING_NAMES is exactly the setting names of the five hosted servers", () => {
  const names = new Set<string>();
  for (const slug of ["sam-gov", "usaspending", "ecfr", "acquisition-gov", "grants-gov"]) {
    const contract = JSON.parse(readFileSync(new URL(`../${slug}/tools-contract.json`, import.meta.url), "utf8"));
    const tools = Object.values(contract.tools ?? contract) as Array<{inputSchema?: {properties?: object}; input_schema?: {properties?: object}}>;
    for (const tool of tools) for (const name of Object.keys((tool.inputSchema ?? tool.input_schema)?.properties ?? {})) names.add(name);
  }
  assert.deepEqual([...SETTING_NAMES].sort(), [...names].sort());
});

test("a failed call is labeled with its type of mistake and our own setting name", () => {
  const x = "Error executing tool x: ";
  for (const [words, expected] of [
    ["sort='award_amount' is not a field USAspending can sort contracts by. Use one of: Award ID.", ["bad_input", "not_a_choice", "sort"]],
    ["generated_award_id='N1' is not a valid generated award id.", ["bad_input", "bad_format", "generated_award_id"]],
    ["max_passages requires opportunity_id or opportunity_number.", ["bad_input", "missing", "max_passages"]],
    ["min_award_ceiling must not be more than max_award_ceiling (got 500000 and 100000).", ["bad_input", "conflict", "min_award_ceiling"]],
    ["keywords has 14 words and phrases. For one opportunity, use at most 10 in a call.", ["bad_input", "too_many", null]],
    ["The text of attachments covers open and forecasted opportunities only, and this one is closed. Open its attachments on its Grants.gov page: https://www.grants.gov/search-results-detail/1", ["bad_input", "other", null]],
    ["date_after (2026-12-27) exceeds the latest available eCFR snapshot (2026-12-22) for title 48.", ["bad_input", "dates", "date_after"]],
    ["date_before (2026-12-27) must be earlier than date_after (2025-01-01).", ["bad_input", "dates", "date_before"]],
    ["part must be from 1 through 53. Got 60.", ["bad_input", "out_of_range", "part"]],
    ["'part' must be a whole number (got 'FAR Part 15').", ["bad_input", "wrong_type", "part"]],
    ["Unknown argument: section. Allowed: keywords, notice_types, posted_from.", ["bad_input", "unknown_setting", null]],
    ["Unknown arguments: query, uei. Allowed: keywords, notice_types.", ["bad_input", "unknown_setting", null]],
    ["uei must be 12 uppercase alphanumeric characters. Got ABC.", ["bad_input", "bad_format", "uei"]],
    ["state_code must be 2-letter USPS (e.g. 'VA', 'CA'). Got Virginia.", ["bad_input", "bad_format", "state_code"]],
    ["country must be 3-character ISO alpha-3 (USA, CAN, GBR).", ["bad_input", "bad_format", "country"]],
    ["List at most 10 agencies, separated by commas.", ["bad_input", "too_many", null]],
    ["include_archived paging supports offset + limit up to 1000 (got 5000).", ["bad_input", "out_of_range", "include_archived"]],
    ["'resource' must be 'faq', 'policy_and_guidance' or 'deviation_guidance' (got 'policy').", ["bad_input", "not_a_choice", "resource"]],
    ["'part' is required.", ["bad_input", "missing", "part"]],
    ["section 'Source selection' matches multiple headings; use a more specific heading.", ["bad_input", "several_matches", "section"]],
    ["section '15.999' was not found in the official source.", ["not_found", "no_match", "section"]],
    ["USAspending has no award with that ID.", ["not_found", "no_match", null]],
    ["Something went wrong reading eCFR's answer. Try again.", ["tool_error", "other", null]],
  ] as Array<[string, unknown[]]>) assert.deepEqual(wrongIn(x + words), expected, words);
  // SAM.gov wraps its message in JSON.
  assert.deepEqual(wrongIn(JSON.stringify({error: "posted_from must be on or before posted_to."})), ["bad_input", "dates", "posted_from"]);
  // Answers that worked, and the government site's own failures, carry no mistake.
  assert.equal(mistakeIn(failed("HTTP 503: Service Unavailable"), "upstream_error"), null);
  assert.equal(mistakeIn(failed("x"), "ok"), null);
});

test("what the caller typed never reaches the log line", async () => {
  const lines: string[] = [];
  const log = console.log;
  console.log = (line: string) => void lines.push(line);
  try {
    for (const words of [
      "lookup_far_clause doesn't take a setting called 'jane_doe_secret'. It accepts: chapter, date.",
      "'part' must be a whole number (got 'jane_doe_secret').",
      "generated_award_id='jane_doe_secret' is not a valid generated award id.",
      "section 'jane_doe_secret' was not found in the official source.",
      "There's no tool named 'jane_doe_secret' on this server.",
      "jane_doe_secret crashed",
      "There's no tool named 'agency' on this server.",
      "section 'agency' was not found in the official source.",
    ]) {
      const call = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_rfo_part", arguments: {section: "jane_doe_secret"}}})).buffer as ArrayBuffer;
      const answer = await logToolCall("acquisition-gov", call, new Response(failed(`Error executing tool x: ${words}`), {status: 200}), Date.now(), "Claude-User");
      assert.ok((await answer.text()).includes(words.slice(0, 10)));  // the caller still gets the full message
    }
  } finally {
    console.log = log;
  }
  assert.equal(lines.length, 8);
  assert.ok(lines.every(line => !line.includes("jane_doe_secret")), lines.join("\n"));
  const records = lines.map(line => JSON.parse(line));
  assert.deepEqual(records.map(r => r.mistake), ["unknown_setting", "wrong_type", "bad_format", "no_match", "unknown_tool", "other", "unknown_tool", "no_match"]);
  assert.deepEqual(records.map(r => r.setting ?? null), [null, "part", "generated_award_id", "section", null, null, null, "section"]);
});

test("withinExactLimit takes a server's own tally for Claude and ChatGPT addresses alike", async () => {
  const seen: number[] = [];
  const ns: CounterNamespace = {
    idFromName: (name: string) => name,
    get: () => ({fetch: async (_url: string, init?: RequestInit) => {
      seen.push(JSON.parse(String(init?.body)).limit);
      return new Response(null, {status: 204});
    }}),
  };
  const open = {limit: async () => ({success: true})};
  const call = (ip: string, subject?: string) => {
    const body = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call",
      params: {name: "t", arguments: {}, ...(subject ? {_meta: {"openai/subject": subject}} : {})}})).buffer as ArrayBuffer;
    const request = new Request("https://x.1102tools.com/mcp", {method: "POST", headers: {"CF-Connecting-IP": ip}, body});
    return withinExactLimit(request, body, {AI_LIMITER: open, RATE_COUNTER: ns}, 600, undefined, 1500);
  };
  await call("160.79.106.12"); // Claude
  await call("3.140.2.201"); // ChatGPT, no user ID
  await call("3.140.2.201", "user-1"); // ChatGPT user
  await call("8.8.8.8");
  assert.deepEqual(seen, [1500, 1500, 600, 600]);
});

test("withinOriginLimit counts a shared Claude or ChatGPT address only when given its own limit", async () => {
  const seen: number[] = [];
  const ns: CounterNamespace = {
    idFromName: (name: string) => name,
    get: () => ({fetch: async (_url: string, init?: RequestInit) => {
      seen.push(JSON.parse(String(init?.body)).limit);
      return new Response(null, {status: 204});
    }}),
  };
  const env = {AI_LIMITER: {limit: async () => ({success: true})}, RATE_COUNTER: ns};
  const body = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "t", arguments: {}}})).buffer as ArrayBuffer;
  const from = (ip: string) => new Request("https://x.1102tools.com/mcp", {method: "POST", headers: {"CF-Connecting-IP": ip}, body});
  await withinOriginLimit(from("160.79.106.12"), body, env, 60);
  await withinOriginLimit(from("160.79.106.12"), body, env, 60, undefined, 600);
  await withinOriginLimit(from("8.8.8.8"), body, env, 60, undefined, 600);
  assert.deepEqual(seen, [600, 60]);
});

test("a hosted-only server's limit, busy and down messages don't point to a local install", async () => {
  const body = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_grants", arguments: {}}})).buffer as ArrayBuffer;
  const request = new Request("https://grants-gov.example/mcp", {method: "POST", headers: {"CF-Connecting-IP": "203.0.113.77"}});
  const limited = await (await rateLimited(request, "Grants.gov", 3000, undefined, body)).json() as any;
  assert.equal(limited.result.content[0].text, "You've reached the hosted Grants.gov limit on calls per minute from your connection. Wait 60 seconds, then try again. The limits are at https://1102tools.com/limits");
  const shared = new Request("https://grants-gov.example/mcp", {method: "POST", headers: {"CF-Connecting-IP": "160.79.106.12"}});
  assert.equal((await (await rateLimited(shared, "Grants.gov", 3000, undefined, body)).json() as any).result.content[0].text,
    "The hosted Grants.gov limit on calls per minute from a shared connection has been reached. Wait 60 seconds, then try again. The limits are at https://1102tools.com/limits");
  const down = await explainUnavailable(body, "Grants.gov").json() as any;
  assert.equal(down.result.content[0].text, "The hosted Grants.gov server is temporarily unavailable. Wait 60 seconds, then try again.");
  const other = await explainUnavailable(body, "eCFR").json() as any;
  assert.match(other.result.content[0].text, /install it locally/);
});
