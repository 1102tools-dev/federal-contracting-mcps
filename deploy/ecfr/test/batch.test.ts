// lookup_far_clause with section_ids (src/batch.ts), through the live eCFR path (src/live.ts).
// The copy's path is covered in worker.test.ts.
import assert from "node:assert/strict";
import {test} from "node:test";
import {callLiveTool, type FetchFn} from "../src/live.ts";

/** eCFR as of 2026-12-17: every section exists except 52.999-99 (404) and 52.998-1 (eCFR down, 503).
 * Sections listed in `slow` answer later, so the order answers arrive in differs from the order asked. */
function ecfr(slow: string[] = []): {fetchFn: FetchFn; sections: string[]} {
  const sections: string[] = [];
  const fetchFn: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("titles.json")) return new Response(JSON.stringify({titles: [{number: 48, up_to_date_as_of: "2026-12-17", reserved: false}]}));
    const id = decodeURIComponent(/section=([^&]+)/.exec(url)?.[1] ?? "");
    sections.push(id);
    if (slow.includes(id)) await new Promise(resolve => setTimeout(resolve, 20));
    if (id === "52.999-99") return new Response('{"error":"No matching content found."}', {status: 404});
    if (id === "52.998-1") return new Response("unavailable", {status: 503});
    return new Response(`<DIV8 N="${id}" TYPE="SECTION"><HEAD>§ ${id} Clause ${id}.</HEAD><P>(a) Text of ${id}.</P></DIV8>`,
      {headers: {"Content-Type": "application/xml"}});
  };
  return {fetchFn, sections};
}

const call = async (args: Record<string, unknown>, fetchFn: FetchFn = ecfr().fetchFn) => await callLiveTool("lookup_far_clause", args, fetchFn) as any;
const errorOf = async (args: Record<string, unknown>) => {
  const res = await call(args);
  assert.equal(res.isError, true);
  return res.content[0].text as string;
};
const clauses = (n: number) => Array.from({length: n}, (_, i) => `52.204-${i + 1}`);

test("section_ids answers each clause in the order asked, shared fields once", async () => {
  const {fetchFn} = ecfr(["15.305"]);
  const res = await call({section_ids: ["15.305", "52.212-4", "DFARS 252.204-7012"]}, fetchFn);
  assert.equal(res.isError, false);
  const answer = res.structuredContent;
  assert.equal(answer.summary, "Looked up 3 clauses: 3 found, 0 not found. Each clause is listed under lookups in the order asked.");
  assert.equal(answer.lookupCount, 3);
  assert.equal(answer.failedLookups, undefined);
  assert.deepEqual(answer.lookups.map((l: any) => [l.section_id, l.section, l.chapter]),
    [["15.305", "15.305", "1"], ["52.212-4", "52.212-4", "1"], ["DFARS 252.204-7012", "252.204-7012", "2"]]);
  assert.deepEqual([answer.date, answer.title], ["2026-12-17", 48]);
  assert.ok(answer.lookups.every((l: any) => !("date" in l) && !("title" in l)));
});

test("one clause per slot is the single-clause answer, which is unchanged", async () => {
  const single = (await call({section_id: "52.212-4", date: "2026-12-17"})).structuredContent;
  assert.equal(single.lookups, undefined);
  assert.deepEqual([single.section, single.date, single.title], ["52.212-4", "2026-12-17", 48]);
  const batch = (await call({section_ids: ["52.212-4", "15.305"], date: "2026-12-17"})).structuredContent;
  const {section_id, ...own} = batch.lookups[0];
  assert.equal(section_id, "52.212-4");
  assert.deepEqual({...own, date: batch.date, title: batch.title}, single);
});

test("up to 10 clauses; 11 are refused before anything is fetched; duplicates count once", async () => {
  const ten = ecfr();
  const res = await call({section_ids: clauses(10)}, ten.fetchFn);
  assert.equal(res.structuredContent.lookupCount, 10);
  assert.deepEqual(ten.sections.sort(), [...clauses(10)].sort());
  const eleven = ecfr();
  const refused = await call({section_ids: clauses(11)}, eleven.fetchFn);
  assert.equal(refused.content[0].text, "Error executing tool lookup_far_clause: section_ids takes at most 10 clauses per call; got 11. Split the list across calls.");
  assert.deepEqual(eleven.sections, []);
  // Ten distinct clauses with repeats (case and spaces ignored) are allowed.
  const repeats = await call({section_ids: [...clauses(10), " 52.204-1 ", "52.204-2"]});
  assert.equal(repeats.structuredContent.lookupCount, 10);
  const mixed = await call({section_ids: ["52.212-4 alt i", "52.212-4 Alt I"]});
  assert.deepEqual(mixed.structuredContent.lookups.map((l: any) => l.section_id), ["52.212-4 alt i"]);
});

test("section_id and section_ids together, an empty list or neither are refused", async () => {
  assert.equal(await errorOf({section_id: "15.305", section_ids: ["52.212-4"]}),
    "Error executing tool lookup_far_clause: Use section_id for one clause or section_ids for several, not both.");
  assert.match(await errorOf({section_ids: []}), /section_ids cannot be empty/);
  assert.match(await errorOf({section_ids: ["  "]}), /section_ids cannot be empty/);
  assert.match(await errorOf({}), /^Error executing tool lookup_far_clause: 'section_id' is required\. Pass section_id for one clause/);
  assert.match(await errorOf({section_ids: "15.305"}), /'section_ids' must be a list/);
  // A list sent as JSON text is read as the list, as for other list settings.
  assert.equal((await call({section_ids: '["15.305", "52.212-4"]'})).structuredContent.lookupCount, 2);
});

test("a clause that fails reports its own error; the others still answer", async () => {
  const res = await call({section_ids: ["15.305", "52.999-99", "2 CFR 200.320", "52.998-1", "52.212-4"]});
  assert.equal(res.isError, false);
  const answer = res.structuredContent;
  assert.equal(answer.summary, "Looked up 5 clauses: 2 found, 1 not found, 2 could not be looked up (see error). "
    + "Each clause is listed under lookups in the order asked.");
  assert.equal(answer.failedLookups, 3);
  assert.deepEqual(answer.lookups.map((l: any) => l.section_id), ["15.305", "52.999-99", "2 CFR 200.320", "52.998-1", "52.212-4"]);
  assert.match(answer.lookups[1].error, /^eCFR has no section 52\.999-99 in Title 48 as of 2026-12-17/);
  assert.match(answer.lookups[2].error, /is in title 2, but lookup_far_clause reads Title 48/);
  assert.match(answer.lookups[3].error, /eCFR/);
  assert.deepEqual([answer.lookups[0].section, answer.lookups[4].section], ["15.305", "52.212-4"]);
  assert.equal(answer.date, "2026-12-17");
});

test("an unexpected failure still fails the whole call", async () => {
  const broken: FetchFn = async (input) => String(input).includes("titles.json")
    ? new Response(JSON.stringify({titles: [{number: 48, up_to_date_as_of: "2026-12-17", reserved: false}]}))
    : ({status: 200, text: async () => { throw new TypeError("boom"); }} as any);
  const res = await call({section_ids: ["15.305", "52.212-4"]}, broken);
  assert.equal(res.isError, true);
  assert.equal(res.structuredContent, undefined);
});
