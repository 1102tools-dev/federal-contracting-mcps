// search_attachments in the Worker's D1 copy of the attachments file, which answers while the origin server cannot: the same
// questions give the same answers as from that server's own file, and a copy that is not whole gives none.
import assert from "node:assert/strict";
import {after, before, beforeEach, mock, test} from "node:test";
import type {DatabaseSync} from "node:sqlite";
import {TURNED_AWAY_HEADER, resetOriginProbes} from "../../shared/edge.ts";
import {RateCounter} from "../../shared/rate-counter.ts";
import index from "../src/index.ts";
import {callTool} from "../src/worker.ts";
import {ATTACHMENTS, FORM, READ_AT, attachmentsD1, buildBucket, buildCopy, buildServed, type Attachment} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());
beforeEach(() => resetOriginProbes());

const UNAVAILABLE = "Error executing tool search_attachments: Attachment search is unavailable right now. Try again shortly. search_grants still works, and get_grant still opens an opportunity's attachments.";
const gap = (n: number) => "Plain filler goes here. ".repeat(n);
const ROWS: Attachment[] = [
  ...ATTACHMENTS,
  {opportunity_id: 101, name: "Code.pdf", text: `${gap(40)}Written in C++ and F#. Small 8(a) firms may apply. Awards up to $500,000 each. ${gap(40)}`},
  {opportunity_id: 102, name: "Terms.pdf", text: `\u{1F600} ${gap(30)}Awards up to $500,000 or $1,500,000. The letter of intent is due May 1.\n--- Page 2 ---\nUse section 8(a) of the act. ${gap(50)}Indirect costs are capped.`},
  {opportunity_id: 103, name: "C.pdf", text: `${gap(10)}Vitamin C and grade C only; 500 000 units; 8 a day. Telehealth.`},
  {opportunity_id: 103, name: "New.pdf", folder: "Full Announcement", text: `Amended announcement: telehealth and lung screening. ${gap(5)}`, announcement_rank: 1, created: "2026-12-01", amendment: 1},
  {opportunity_id: 103, name: "Old.pdf", folder: "Full Announcement", text: `First announcement: telehealth and lung screening, letter of intent. ${gap(5)}`, announcement_rank: 2, created: "2026-10-01"},
  {opportunity_id: 104, name: "Marked.docx", text: "The applicant must provide a\n--- Page 3 ---\nclear and justified rationale. Cost sharing is not required.", marked_up: 1, updated: "2026-12-20"},
  {opportunity_id: 105, name: "NSF page", source: "nsf", url: "https://www.nsf.gov/x/y/z", text: `Telehealth page. ${gap(20)}`, page_state: "archived", page_state_note: "Program status: Archived", replaced_by: "NSF 27-1"},
  {opportunity_id: 106, name: "Form.pdf", text: FORM},
  {opportunity_id: 106, name: "Café.txt", text: "Résumé and café: naïve TELEHEALTH words; co-operative agreements, U.S. citizens."},
];

type Args = Record<string, unknown>;
const served = buildServed(ROWS);
const origin = {DB: d1(buildDatabase()), ATTACHMENTS_DB: attachmentsD1(served)};
const standIn = (copy: DatabaseSync = buildCopy(served)) => ({DB: d1(buildDatabase()), ATTACHMENTS_INDEX: d1(copy), ATTACHMENTS: buildBucket(served)});
const ask = async (args: Args, env: object, name = "search_attachments") => await callTool(name, args, env as any) as any;
async function quiet<T>(run: (lines: string[]) => Promise<T>): Promise<T> {
  const lines: string[] = [];
  const log = mock.method(console, "log", (line: string) => { lines.push(line); });
  try { return await run(lines); } finally { log.mock.restore(); }
}

const KEYWORDS = [
  // Words, and forms of them the index joins.
  "telehealth", "TELEHEALTH screening", "announcement", "award", "resume cafe", "the", "cost sharing", "lobbying certification",
  // Phrases, over the end of a page too.
  '"letter of intent"', '"lung screening" telehealth', '"clear and justified rationale"', '"provide a clear"',
  // What the index cannot tell.
  "C++", "F#", "8(a)", "$500,000", '"$500,000"', "C++ 8(a)", "U.S.", "co-operative", "C",
  // Words to leave out.
  "telehealth -lung", 'telehealth -"letter of intent"', "filler -C++", "filler -8(a) -$500,000", "$500,000 -C++",
  // Nothing found.
  "zebrafish", '"intent of letter"', "telehealth zebrafish", "C++ zebrafish",
];

test("the copy is the same rows in another order, its index made a text at a time", () => {
  const copy = buildCopy(served);
  const rows = (db: DatabaseSync, sql: string) => JSON.stringify(db.prepare(sql).all());
  for (const sql of ["SELECT * FROM attachments ORDER BY 1, 2", "SELECT * FROM files ORDER BY 1", "SELECT * FROM meta ORDER BY 1"]) assert.equal(rows(copy, sql), rows(served, sql));
  assert.notEqual(rows(copy, "SELECT rowid, file_id FROM files ORDER BY 2"), rows(served, "SELECT rowid, file_id FROM files ORDER BY 2"));
});

test("across opportunities every search gives the same answer, notes, order, passages and refusals included", async () => {
  const env = standIn();
  let found = 0;
  for (const keywords of KEYWORDS) {
    for (const more of [{}, {limit: 2}, {limit: 2, offset: 2}, {offset: 50}]) {
      const [ours, theirs] = [await ask({keywords, ...more}, env), await ask({keywords, ...more}, origin)];
      assert.deepEqual(ours, theirs, JSON.stringify({keywords, ...more}));
      assert.equal(ours.isError, false, keywords);
      found += ours.structuredContent.returned;
    }
  }
  assert.ok(found > 100, `${found} results compared`);
  assert.equal((await ask({keywords: "zebrafish"}, env)).structuredContent.total_matches, 0);
  const exact = (await ask({keywords: "C++"}, env)).structuredContent.results;
  assert.deepEqual(exact.map((grant: any) => grant.opportunity_id), [101], "grade C and vitamin C are not C++");
  assert.match(exact[0].attachments[0].snippet, /C\+\+/);
});

test("inside one opportunity every search gives the same answer", async () => {
  const env = standIn();
  for (const keywords of [...KEYWORDS, 'telehealth "letter of intent" C++ 8(a) $500,000 indirect zebrafish']) {
    for (const more of [{opportunity_id: 101}, {opportunity_id: 102, max_passages: 1}, {opportunity_number: "FDA-26-010"}, {opportunity_id: 105}, {opportunity_id: 106}]) {
      assert.deepEqual(await ask({keywords, ...more}, env), await ask({keywords, ...more}, origin), JSON.stringify({keywords, ...more}));
    }
  }
  const {results: [grant]} = (await ask({keywords: "telehealth -lung", opportunity_id: 103}, env)).structuredContent;
  assert.ok(grant.attachments.length, "something is found, and was compared");
});

test("filters that need the opportunities' own records, in the other database, give the same answer", async () => {
  const env = standIn();
  const filters: Args[] = [{agency: "NIH"}, {agency: "HHS"}, {agency: "no such agency"}, {eligibility: ["06"]}, {eligibility: ["23", "99"]}, {statuses: ["forecasted"]}, {statuses: ["posted"], closing_to: "2027-01-15"},
    {posted_from: "2026-12-01"}, {closing_from: "2027-01-01", closing_to: "2027-03-01"}, {min_award_ceiling: 400_000}, {max_award_ceiling: 1_000_000, agency: "NIH"}, {min_award_ceiling: 900_000_000}];
  let some = 0;
  for (const filter of filters) {
    for (const keywords of ["telehealth", "$500,000", "lobbying -cancer"]) {
      for (const one of [{}, {opportunity_id: 102}]) {
        const [ours, theirs] = [await ask({keywords, ...filter, ...one}, env), await ask({keywords, ...filter, ...one}, origin)];
        assert.deepEqual(ours, theirs, JSON.stringify({keywords, ...filter, ...one}));
        some += ours.structuredContent.returned;
      }
    }
  }
  assert.ok(some > 20, `${some} results compared`);
  // Neither database is asked for a table of the other.
  assert.ok(env.ATTACHMENTS_INDEX.log.length && env.ATTACHMENTS_INDEX.log.every(({sql}) => !/\bgrant(?:s|_)/.test(sql)));
  assert.ok(env.DB.log.every(({sql}) => !/\battachments\b|files/.test(sql)));
});

test("mistakes and closed opportunities are refused alike", async () => {
  const env = standIn();
  for (const args of [{keywords: ""}, {keywords: "a", limit: 0}, {keywords: "telehealth", opportunity_id: 109}, {keywords: "telehealth", opportunity_id: 999}, {keywords: "telehealth", statuses: ["closed"]},
    {keywords: "telehealth", max_passages: 3}, {keywords: "-telehealth"}]) {
    assert.deepEqual(await ask(args, env), await ask(args, origin), JSON.stringify(args));
  }
});

test("while the copy is missing, empty, half filled, of another layout or failing, a search is refused as before and not kept; nothing else changes", async () => {
  const changed = (...statements: string[]) => { const copy = buildCopy(served); for (const sql of statements) copy.exec(sql); return d1(copy); };
  const failing = {prepare: () => { throw new Error("D1_ERROR: secretword"); }, batch: async () => { throw new Error("D1_ERROR: secretword"); }};
  const empty = d1(new (served.constructor as any)(":memory:"));
  const states: [string, unknown, string | null][] = [
    ["missing", undefined, null],
    ["empty", empty, "copy_not_loaded"],
    ["tables only", changed("DELETE FROM attachments", "DELETE FROM meta"), "copy_not_loaded"],
    ["first load under way", changed("DELETE FROM meta"), "copy_not_loaded"],
    ["a day's changes under way", changed("DELETE FROM meta WHERE key = 'last_run_at'"), "copy_not_loaded"],
    ["another layout", changed("UPDATE meta SET value = '4' WHERE key = 'schema_version'"), "layout"],
    ["failing", failing, "copy"],
  ];
  for (const [name, copy, where] of states) {
    for (const args of [{keywords: "telehealth"}, {keywords: "C++"}, {keywords: "telehealth", opportunity_id: 101}, {keywords: "zebrafish"}]) {
      let kept = true;
      const env = {...standIn(), ATTACHMENTS_INDEX: copy, ATTACHMENTS_FAILED: () => { kept = false; }};
      await quiet(async lines => {
        const answer = await ask(args, env);
        assert.deepEqual([answer.isError, answer.content[0].text, kept], [true, UNAVAILABLE, false], `${name} ${JSON.stringify(args)}`);
        assert.ok(!lines.join().includes("secretword") && !lines.join().includes("telehealth"));
        assert.deepEqual([...new Set(lines.map(line => JSON.parse(line).where))], where ? [where] : []);
        assert.equal((await ask({opportunity_id: 101}, env, "get_grant")).structuredContent.attachments.total, 6);
      });
    }
  }
});

test("a read that fails once is asked again", async () => {
  const {ATTACHMENTS_INDEX: copy, ...rest} = standIn();
  let failures = 1;
  const flaky = {...copy, batch: async (statements: any[]) => { if (failures-- > 0) throw new Error("D1_ERROR: overloaded"); return copy.batch(statements); }};
  await quiet(async lines => {
    assert.deepEqual(await ask({keywords: "telehealth"}, {...rest, ATTACHMENTS_INDEX: flaky}), await ask({keywords: "telehealth"}, origin));
    assert.deepEqual(lines, ['{"event":"attachments_failed","where":"copy"}']);
  });
});

test("a copy that is brought up to date during a search gives no answer made of both", async () => {
  for (const args of [{keywords: "telehealth"}, {keywords: "C++"}, {keywords: "zebrafish"}, {keywords: "telehealth", opportunity_id: 101}]) {
    for (const change of ["UPDATE meta SET value = '2026-12-30T11:40:00Z' WHERE key = 'last_run_at'", "DELETE FROM meta WHERE key = 'last_run_at'"]) {
      const sqlite = buildCopy(served);
      const {ATTACHMENTS_INDEX: copy, ...rest} = standIn(sqlite);
      // After every read of the run, so that trying again does not help either.
      let day = 30;
      const moving = {...copy, batch: async (statements: any[]) => {
        const answer = await copy.batch(statements);
        sqlite.exec(change.replace("30T", `${++day}T`));
        return answer;
      }};
      await quiet(async () => assert.equal((await ask(args, {...rest, ATTACHMENTS_INDEX: moving})).content[0].text, UNAVAILABLE, `${JSON.stringify(args)} ${change}`));
    }
  }
});

test("one attachment's text, the list and the data status still come from the bucket, and never ask the copy", async () => {
  const env = {...standIn(), ATTACHMENTS_INDEX: {prepare() { throw new Error("read"); }, batch() { throw new Error("read"); }}};
  for (const args of [{opportunity_id: 101}, {opportunity_id: 101, attachment_index: 0}, {opportunity_id: 102, attachment_index: 1}]) {
    assert.deepEqual(await ask(args, env, "get_grant"), await ask(args, origin, "get_grant"));
  }
  const {attachments} = (await ask({}, env, "get_data_status")).structuredContent;
  assert.deepEqual([attachments.loaded, attachments.last_read_at], [true, READ_AT]);
});

test("the Worker never holds many long texts at once", async () => {
  const rows = Array.from({length: 6}, (_, i) => ({opportunity_id: 101 + i, name: `${i}.pdf`, text: `${i} ${gap(70_000)}Written in ${i % 2 ? "C++" : "C"}. Submit early.`}));
  const file = buildServed(rows);
  const env = {DB: d1(buildDatabase()), ATTACHMENTS_INDEX: d1(buildCopy(file))};
  const answer = (await ask({keywords: "C++"}, env)).structuredContent;
  assert.deepEqual(answer.results.map((grant: any) => grant.opportunity_id).sort(), [102, 104, 106]);
  const reads = env.ATTACHMENTS_INDEX.log.filter(({sql}) => /^SELECT file_id, text FROM files WHERE file_id IN \(SELECT value/.test(sql)).map(({values}) => JSON.parse(values[0] as string).length);
  assert.deepEqual(reads, [2, 2, 2, 2, 1], "1.7 million characters each: two at a time to look through, and again for the passages");
  // Each word's marked texts are asked for by themselves.
  const inside = {...env, ATTACHMENTS_INDEX: d1(buildCopy(file))};
  assert.deepEqual(await ask({keywords: "written submit C++", opportunity_id: 102}, inside), await ask({keywords: "written submit C++", opportunity_id: 102}, {DB: env.DB, ATTACHMENTS_DB: attachmentsD1(file)}));
  const marked = inside.ATTACHMENTS_INDEX.log.filter(({sql}) => /highlight/.test(sql)).map(({batch}) => batch);
  assert.ok(marked.length >= 2 && new Set(marked).size === marked.length);
});

test("through the production Worker with the origin server down: the same answer as that server's, under the lower limit, which is counted before the copy is read", async () => {
  const down = mock.method(globalThis, "fetch", (async () => { throw new TypeError("fetch failed"); }) as any);
  const asked: {limit: number}[] = [];
  let refuse = false;
  const objects = new Map<string, RateCounter>();
  const RATE_COUNTER = {idFromName: (name: string) => name, get: (id: string) => ({fetch: async (url: string, init?: RequestInit) => {
    const request = JSON.parse(String(init?.body ?? "{}"));
    asked.push(request);
    if (!objects.has(id)) objects.set(id, new RateCounter());
    // The rest of a minute's calls, and those that wait in line.
    if (refuse) for (let i = 0; i < 900; i++) await objects.get(id)!.fetch(new Request(url, init));
    return objects.get(id)!.fetch(new Request(url, init));
  }})};
  const env = {...standIn(), REQUEST_LIMITER: {limit: async () => ({success: true})}, RATE_COUNTER, RELEASE_SHA: "abc123", ORIGIN_URL: "https://copy-origin.test", ORIGIN_SECRET: "s3cret"} as any;
  const post = (args: Args) => index.fetch(new Request("https://grants-gov.1102tools.com/mcp", {method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json", "CF-Connecting-IP": "198.51.100.7"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_attachments", arguments: args}})}), env, {waitUntil() {}, passThroughOnException() {}} as any);
  try {
    await quiet(async () => {
      const response = await post({keywords: "telehealth", agency: "NIH"});
      assert.equal(response.headers.get("X-1102tools-Backend"), "backup");
      assert.deepEqual((await response.json() as any).result, JSON.parse(JSON.stringify(await ask({keywords: "telehealth", agency: "NIH"}, origin))));
      assert.deepEqual(asked.map(({limit}) => limit), [3000, 600]);
      refuse = true;
      const read = env.ATTACHMENTS_INDEX.log.length;
      assert.equal((await post({keywords: "lung"})).headers.get(TURNED_AWAY_HEADER), "1");
      assert.equal(env.ATTACHMENTS_INDEX.log.length, read);
    });
  } finally { down.mock.restore(); }
});
