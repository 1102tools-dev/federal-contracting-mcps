// Run: node --test deploy/shared/retired.test.ts
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {HANDSHAKE_VERSIONS, MODERN_VERSION, RETIRED_TOOL, instructions, retiredMessage, retiredWorker, setupUrl, type RetiredService} from "./retired.ts";

const ROOT = new URL("../", import.meta.url);
const SLUGS = ["gsa-perdiem", "bls-oews", "federal-register", "regulations-gov", "gsa-calc"];
const SERVICE: RetiredService = {slug: "gsa-perdiem", name: "GSA Per Diem", packageDir: "gsa-perdiem-mcp",
  downloads: {data: "GSA Per Diem rate", url: "https://1102tools.com/perdiem-downloads"}, openaiChallenge: "token-123"};
const worker = retiredWorker(SERVICE, {pingMs: 5, maxMs: 12});
const BASE = "https://gsa-perdiem.1102tools.com";

const META = {"io.modelcontextprotocol/protocolVersion": MODERN_VERSION, "io.modelcontextprotocol/clientCapabilities": {}};

function post(body: unknown, headers: Record<string, string> = {}): Promise<Response> {
  return worker.fetch(new Request(`${BASE}/mcp`, {
    method: "POST",
    headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream", ...headers},
    body: typeof body === "string" ? body : JSON.stringify(body),
  }));
}
const modern = (method: string, params: Record<string, unknown> = {}, id: unknown = 1) =>
  post({jsonrpc: "2.0", id, method, params: {...params, _meta: META}},
    {"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": method});

for (const version of HANDSHAKE_VERSIONS) {
  test(`initialize, tools/list and tools/call succeed on ${version}`, async () => {
    const headers = {"MCP-Protocol-Version": version};
    const init = await post({jsonrpc: "2.0", id: 1, method: "initialize",
      params: {protocolVersion: version, capabilities: {}, clientInfo: {name: "claude-ai", version: "0.1.0"}}});
    assert.equal(init.status, 200);
    const {result} = await init.json() as any;
    assert.equal(result.protocolVersion, version);
    assert.deepEqual(result.capabilities, {tools: {listChanged: false}});
    assert.equal(result.serverInfo.name, "gsa-perdiem");
    assert.equal(result.instructions, instructions(SERVICE));
    assert.ok(result.instructions.includes(setupUrl(SERVICE)));

    const notified = await post({jsonrpc: "2.0", method: "notifications/initialized"}, headers);
    assert.equal(notified.status, 202);
    assert.equal(await notified.text(), "");

    const list = await (await post({jsonrpc: "2.0", id: 2, method: "tools/list", params: {}}, headers)).json() as any;
    assert.deepEqual(list.result.tools.map((t: any) => t.name), [RETIRED_TOOL]);
    assert.equal(list.result.tools[0].annotations.readOnlyHint, true);
    assert.deepEqual(list.result.tools[0].inputSchema, {type: "object", properties: {}, additionalProperties: false});

    const call = await (await post({jsonrpc: "2.0", id: 3, method: "tools/call", params: {name: RETIRED_TOOL, arguments: {}}}, headers)).json() as any;
    assert.equal(call.result.isError, false);
    assert.equal(call.result.content[0].text, retiredMessage(SERVICE));
  });
}

test("an unknown handshake version is answered with the newest one", async () => {
  const res = await post({jsonrpc: "2.0", id: 1, method: "initialize", params: {protocolVersion: "2099-01-01", capabilities: {}}});
  assert.equal((await res.json() as any).result.protocolVersion, HANDSHAKE_VERSIONS[0]);
});

test("a tool name saved before the retirement gets the same notice, not an error", async () => {
  const body = await (await post({jsonrpc: "2.0", id: 9, method: "tools/call", params: {name: "lookup_zip_perdiem", arguments: {zip_code: "22201"}}})).json() as any;
  assert.equal(body.result.isError, false);
  assert.match(body.result.content[0].text, /no longer supported/);
});

test("ping, empty prompt and resource lists, and unknown methods", async () => {
  assert.deepEqual((await (await post({jsonrpc: "2.0", id: 1, method: "ping"})).json() as any).result, {});
  assert.deepEqual((await (await post({jsonrpc: "2.0", id: 2, method: "prompts/list"})).json() as any).result, {prompts: []});
  assert.deepEqual((await (await post({jsonrpc: "2.0", id: 3, method: "resources/list"})).json() as any).result, {resources: []});
  const unknown = await (await post({jsonrpc: "2.0", id: 4, method: "sampling/createMessage"})).json() as any;
  assert.equal(unknown.error.code, -32601);
});

test("client responses and batches of notifications get 202; a batch of requests gets replies", async () => {
  assert.equal((await post({jsonrpc: "2.0", id: 5, result: {}})).status, 202);
  assert.equal((await post([{jsonrpc: "2.0", method: "notifications/initialized"}])).status, 202);
  const replies = await (await post([{jsonrpc: "2.0", id: 1, method: "ping"}, {jsonrpc: "2.0", method: "notifications/x"}])).json() as any;
  assert.deepEqual(replies, [{jsonrpc: "2.0", id: 1, result: {}}]);
});

test("malformed bodies are JSON-RPC errors", async () => {
  const parse = await post("{nope");
  assert.equal(parse.status, 400);
  assert.equal((await parse.json() as any).error.code, -32700);
  const invalid = await post({id: 1, method: "ping"});
  assert.equal(invalid.status, 400);
  assert.equal((await invalid.json() as any).error.code, -32600);
  const big = await post(JSON.stringify({jsonrpc: "2.0", id: 1, method: "ping", params: {pad: "x".repeat(70_000)}}));
  assert.equal(big.status, 413);
});

test(`${MODERN_VERSION}: server/discover, tools/list and tools/call`, async () => {
  const discover = await (await modern("server/discover")).json() as any;
  assert.deepEqual(discover.result.supportedVersions, [MODERN_VERSION]);
  assert.equal(discover.result.resultType, "complete");
  assert.equal(discover.result.instructions, instructions(SERVICE));
  assert.equal(discover.result._meta["io.modelcontextprotocol/serverInfo"].name, "gsa-perdiem");

  const list = await (await modern("tools/list")).json() as any;
  assert.deepEqual(list.result.tools.map((t: any) => t.name), [RETIRED_TOOL]);
  assert.equal(list.result.resultType, "complete");

  const call = await (await modern("tools/call", {name: RETIRED_TOOL, arguments: {}})).json() as any;
  assert.equal(call.result.content[0].text, retiredMessage(SERVICE));
  assert.equal(call.result.resultType, "complete");

  const init = await (await modern("initialize", {protocolVersion: MODERN_VERSION, capabilities: {}})).json() as any;
  assert.equal(init.error.code, -32601);

  const note = await post({jsonrpc: "2.0", method: "notifications/cancelled", params: {_meta: META}},
    {"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "notifications/cancelled"});
  assert.equal(note.status, 202);
});

test(`${MODERN_VERSION}: subscriptions/listen acknowledges, pings and ends`, async () => {
  const res = await modern("subscriptions/listen", {notifications: {toolsListChanged: true, promptsListChanged: false}}, "sub-1");
  assert.equal(res.headers.get("Content-Type"), "text/event-stream");
  const text = await res.text();
  assert.match(text, /notifications\/subscriptions\/acknowledged/);
  assert.match(text, /"notifications":\{"toolsListChanged":true\}/);
  assert.match(text, /: ping/);
  assert.match(text, /"id":"sub-1","result":\{"_meta":\{"io.modelcontextprotocol\/subscriptionId":"sub-1"\},"resultType":"complete"\}/);
});

test("an unsupported protocol version header is refused with the supported list", async () => {
  const res = await post({jsonrpc: "2.0", id: 7, method: "tools/list", params: {}}, {"MCP-Protocol-Version": "2030-01-01"});
  assert.equal(res.status, 400);
  const body = await res.json() as any;
  assert.equal(body.id, 7);
  assert.equal(body.error.code, -32022);
  assert.ok(body.error.data.supported.includes(MODERN_VERSION));
});

test("/health is 200 with status retired; GET /mcp is 405; foreign Origin is 403", async () => {
  const health = await worker.fetch(new Request(`${BASE}/health`));
  assert.equal(health.status, 200);
  assert.deepEqual(await health.json(), {status: "retired", service: "gsa-perdiem", tools: 1});
  assert.equal((await worker.fetch(new Request(`${BASE}/health`, {method: "HEAD"}))).status, 200);
  assert.equal((await worker.fetch(new Request(`${BASE}/mcp`))).status, 405);
  const foreign = await worker.fetch(new Request(`${BASE}/mcp`, {method: "POST", headers: {Origin: "https://evil.example"}, body: "{}"}));
  assert.equal(foreign.status, 403);
});

test("home, privacy, terms, support and the ChatGPT domain token are served", async () => {
  for (const path of ["/", "/privacy", "/terms", "/support"]) {
    const res = await worker.fetch(new Request(`${BASE}${path}`));
    assert.equal(res.status, 200, path);
    assert.match(res.headers.get("Content-Type") ?? "", /text\/plain/);
    assert.match(await res.text(), /no longer supported/, path);
  }
  const privacy = await (await worker.fetch(new Request(`${BASE}/privacy`))).text();
  assert.match(privacy, /Nothing is collected or kept by 1102tools/);
  assert.equal(await (await worker.fetch(new Request(`${BASE}/.well-known/openai-apps-challenge`))).text(), "token-123");
  assert.equal((await worker.fetch(new Request(`${BASE}/nope`))).status, 404);
});

test("the notice renders with the server's name, setup link and downloads page", () => {
  const setup = "https://github.com/1102tools-dev/federal-contracting-mcps/tree/main/servers/gsa-perdiem-mcp#installation";
  const focus = "To give the core servers long-term support, 1102tools now focuses on SAM.gov, USAspending and eCFR. "
    + "Acquisition.gov stays hosted until the Revolutionary FAR Overhaul (RFO) is complete.";
  assert.equal(retiredMessage(SERVICE), [
    "The hosted GSA Per Diem server is no longer supported.",
    `It still works as a free local install in the Claude or ChatGPT desktop app: ${setup}. `
      + "No setup skills needed: give your AI the link and ask it to install the server or walk you through it.",
    "The official GSA Per Diem rate files are also free to download, ready for a spreadsheet or your own AI tools: https://1102tools.com/perdiem-downloads",
    focus,
  ].join("\n\n"));
  assert.equal(instructions(SERVICE),
    `The hosted GSA Per Diem server is no longer supported. It still works as a free local install in the Claude or ChatGPT desktop app: ${setup}.`);
  // No downloads page: the paragraph is left out.
  const calc = retiredMessage({slug: "gsa-calc", name: "GSA CALC+", packageDir: "gsa-calc-mcp"});
  assert.equal(calc.split("\n\n").length, 3);
  assert.doesNotMatch(calc, /download/);
  assert.ok(calc.endsWith(focus));
});

test("no user-facing sentence uses first person or 'plain English'", () => {
  const text = [retiredMessage(SERVICE), ...["/", "/privacy", "/terms", "/support"].map(p => p)].join(" ");
  const pages = readFileSync(new URL("./retired.ts", import.meta.url), "utf8");
  for (const banned of [/\bplain English\b/i, /\b(I|we|our|us)\b(?![-.])/]) {
    assert.doesNotMatch(text, banned);
    // Only the wording strings matter; code identifiers never contain these words.
    for (const literal of pages.match(/`[^`]*`|"[^"\n]*"/g) ?? []) assert.doesNotMatch(literal, banned, literal);
  }
});

for (const slug of SLUGS) {
  test(`${slug}: retired entry answers MCP and its wrangler config has no bindings`, async () => {
    const mod = await import(new URL(`${slug}/src/retired.ts`, ROOT).href);
    const res = await mod.default.fetch(new Request(`https://${slug}.1102tools.com/mcp`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: RETIRED_TOOL, arguments: {}}}),
    }));
    const text = (await res.json() as any).result.content[0].text as string;
    assert.ok(text.includes(`/servers/`) && text.includes("#installation"));
    const downloads: Record<string, string> = {"gsa-perdiem": "/perdiem-downloads", "bls-oews": "/bls-downloads", "federal-register": "/federal-register-downloads"};
    if (downloads[slug]) assert.ok(text.includes(`https://1102tools.com${downloads[slug]}`));
    else assert.doesNotMatch(text, /download/);

    const live = JSON.parse(readFileSync(new URL(`${slug}/wrangler.jsonc`, ROOT), "utf8"));
    const retired = JSON.parse(readFileSync(new URL(`${slug}/wrangler.retired.jsonc`, ROOT), "utf8"));
    assert.equal(retired.main, "src/retired.ts");
    assert.equal(retired.name, live.name);
    assert.equal(retired.env.production.name, live.env.production.name);
    assert.deepEqual(retired.env.production.routes, live.env.production.routes);
    assert.deepEqual(retired.migrations, live.migrations);
    for (const config of [retired, retired.env.production]) {
      for (const key of ["containers", "durable_objects", "ratelimits", "vars", "kv_namespaces", "d1_databases", "secrets"]) {
        assert.equal(config[key], undefined, `${slug} ${key}`);
      }
    }
    // Every class the migrations leave alive is exported (as an inert stub).
    const alive = new Set<string>();
    for (const m of retired.migrations) {
      for (const c of [...(m.new_sqlite_classes ?? []), ...(m.new_classes ?? [])]) alive.add(c);
      for (const c of m.deleted_classes ?? []) alive.delete(c);
    }
    for (const c of alive) assert.equal(typeof mod[c], "function", `${slug} exports ${c}`);

    // The ChatGPT domain token is the one the live server serves.
    const token = await (await mod.default.fetch(new Request(`https://${slug}.1102tools.com/.well-known/openai-apps-challenge`))).text();
    assert.ok(readFileSync(new URL(`${slug}/src/public-docs.ts`, ROOT), "utf8").includes(`"${token}"`));
  });
}
