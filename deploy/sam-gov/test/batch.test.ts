import {test} from "node:test";
import assert from "node:assert/strict";
import {batchRequest, runBatch, MAX_BATCH_UEIS, MAX_BATCH_NAMES, type BatchSpec} from "../src/batch.ts";
import {ToolError} from "../src/public-types.ts";
import {searchEntities} from "../src/entity-tools.ts";
import {searchExclusions} from "../src/exclusion-tools.ts";

const SPECS: BatchSpec[] = [
  {listKey: "ueis", singleKey: "uei", max: MAX_BATCH_UEIS, what: "UEI"},
  {listKey: "entity_names", singleKey: "entity_name", max: MAX_BATCH_NAMES, what: "name"},
];
const UEI = (n: number) => `ABCDEFGH${String(n).padStart(4, "0")}`;

test("a single lookup is not a batch", () => {
  assert.equal(batchRequest({uei: UEI(1)}, SPECS), null);
});

test("batch limits: 50 UEIs, 10 names, one list, not with the single field", () => {
  assert.equal(batchRequest({ueis: Array.from({length: 50}, (_, i) => UEI(i))}, SPECS)?.values.length, 50);
  assert.throws(() => batchRequest({ueis: Array.from({length: 51}, (_, i) => UEI(i))}, SPECS), /at most 50 UEIs/);
  assert.throws(() => batchRequest({entity_names: Array.from({length: 11}, (_, i) => `Acme ${i}`)}, SPECS), /at most 10 names/);
  assert.throws(() => batchRequest({ueis: [UEI(1)], entity_names: ["Acme"]}, SPECS), /one list per call/);
  assert.throws(() => batchRequest({ueis: [UEI(1)], uei: UEI(2)}, SPECS), /not both/);
  assert.throws(() => batchRequest({ueis: []}, SPECS), /cannot be empty/);
  assert.throws(() => batchRequest({ueis: "ABC"}, SPECS), /must be a list/);
});

test("duplicates are looked up once, case-insensitively", () => {
  assert.deepEqual(batchRequest({ueis: [UEI(1), UEI(1).toLowerCase(), UEI(2)]}, SPECS)?.values, [UEI(1), UEI(2)]);
});

test("each value runs with the other filters; order kept; shared fields and notes stated once", async () => {
  const seen: Record<string, unknown>[] = [];
  const answer = await runBatch({entity_names: ["Acme", "Zeta"], state_province: "VA"}, batchRequest({entity_names: ["Acme", "Zeta"]}, SPECS)!, async args => {
    seen.push(args);
    await new Promise(r => setTimeout(r, args.entity_name === "Acme" ? 10 : 0));
    return {totalRecords: args.entity_name === "Acme" ? 2 : 0, file_date: "2026-12-21", source: "extract", notes: ["shared", `only ${args.entity_name}`]};
  });
  assert.deepEqual(seen.map(a => a.state_province), ["VA", "VA"]);
  assert.ok(seen.every(a => !("entity_names" in a)));
  assert.deepEqual(answer.lookups.map((l: any) => l.entity_name), ["Acme", "Zeta"]);
  assert.equal(answer.file_date, "2026-12-21");
  assert.deepEqual(answer.notes, ["shared"]);
  assert.deepEqual(answer.lookups[0].notes, ["only Acme"]);
  assert.equal(answer.lookups[0].file_date, undefined);
  assert.match(answer.summary, /2 names: 1 with a match, 1 with none/);
});

test("a lookup that fails reports its error and the rest still answer", async () => {
  const answer = await runBatch({}, {spec: SPECS[0], values: [UEI(1), UEI(2)]}, async args => {
    if (args.uei === UEI(2)) throw new ToolError("bad one");
    return {totalRecords: 1};
  });
  assert.equal(answer.failedLookups, 1);
  assert.deepEqual(answer.lookups[1], {uei: UEI(2), error: "bad one"});
  assert.equal(answer.lookups[0].totalRecords, 1);
});

test("an unexpected failure is not hidden as a per-lookup error", async () => {
  await assert.rejects(runBatch({}, {spec: SPECS[0], values: [UEI(1)]}, async () => {throw new Error("origin down");}), /origin down/);
});

test("search_entities and search_exclusions validate the list before any lookup", async () => {
  const db = {prepare() {throw new Error("should not query");}} as any;
  await assert.rejects(searchEntities(db, {ueis: Array.from({length: 51}, (_, i) => UEI(i))}), /at most 50 UEIs/);
  await assert.rejects(searchEntities(db, {legal_business_names: Array.from({length: 11}, (_, i) => `Acme ${i}`)}), /at most 10 names/);
  await assert.rejects(searchExclusions(db, {ueis: [UEI(1)], uei: UEI(2)}), /not both/);
});

test("get_opportunity bundles up to 10 notices and refuses attachment text in a bundle", async () => {
  const {getOpportunities} = await import("../src/tools.ts");
  const db = {prepare() {throw new Error("should not query");}} as any;
  const ids = (n: number) => Array.from({length: n}, (_, i) => i.toString(16).padStart(32, "a"));
  await assert.rejects(getOpportunities(db, {notice_ids: ids(11)}), /at most 10 notices/);
  await assert.rejects(getOpportunities(db, {notice_ids: ids(2), attachment_index: 0}), /attachment_index works with one notice only/);
  await assert.rejects(getOpportunities(db, {notice_ids: ids(1), notice_id: ids(2)[1]}), /not both/);
  await assert.rejects(getOpportunities(db, {solicitation_numbers: ["A", "B"], notice_ids: ids(1)}), /one list per call/);
});

test("found() decides what counts as a match", async () => {
  const answer = await runBatch({}, {spec: {listKey: "notice_ids", singleKey: "notice_id", max: 5, what: "notice"}, values: ["a", "b"]},
    async a => ({found: a.notice_id === "a"}), r => r.found === true);
  assert.match(answer.summary, /2 notices: 1 with a match, 1 with none/);
});
