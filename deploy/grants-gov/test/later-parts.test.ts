// get_grant with attachment_offset above 0: the part asked for, without the rest of the record.
import assert from "node:assert/strict";
import {after, before, mock, test} from "node:test";
import {outcome} from "../src/outcomes.ts";
import {TOOLS} from "../src/tools.ts";
import {callTool} from "../src/worker.ts";
import {LONG, attachmentsD1, buildAttachments, buildBucket, type Attachment} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

const page = (id: number) => `https://www.grants.gov/search-results-detail/${id}`;
const LEFT_OUT = "The rest of this opportunity's record is left out when attachment_offset is above 0. For it, call get_grant with only the opportunity_id.";
const OCR = "[This page was read from an image. Check figures against the original file.]";
const VERSIONS: Attachment[] = [
  {opportunity_id: 101, name: "NOFO.pdf", folder: "Full Announcement", created: "2026-11-01", text: `Old rules. ${OCR} ${"Old. ".repeat(50)}`, announcement_rank: 2, marked_up: 0},
  {opportunity_id: 101, name: "NOFO 2.pdf", folder: "Revised Full Announcement", created: "2026-12-01", updated: "2026-12-05", text: "New rules. ".repeat(30), announcement_rank: 1, marked_up: 0},
  {opportunity_id: 101, name: "NOFO 2 redline.pdf", folder: "Revised Full Announcement", created: "2026-12-01", text: "Marked rules. ".repeat(30), announcement_rank: 1, marked_up: 1},
];
type Env = {ATTACHMENTS_DB?: unknown; ATTACHMENTS?: unknown};
const from = (rows?: Attachment[], meta?: Record<string, string>): Env => ({ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", rows, meta))});
const call = async (args: Record<string, unknown>, env: Env = from(), sqlite = buildDatabase()) => await callTool("get_grant", args, {DB: d1(sqlite), ...env} as any) as any;
const get = async (args: Record<string, unknown>, env?: Env, sqlite?: ReturnType<typeof buildDatabase>) => {
  const result = await call(args, env, sqlite);
  assert.equal(result.isError, false, result.content[0].text);
  return result.structuredContent;
};

test("a later part has the opportunity's name, dates and link, the attachment, its text and nothing else", async () => {
  const later = await get({opportunity_id: 101, attachment_index: 0, attachment_offset: 12_000, attachment_max_chars: 500});
  assert.deepEqual(later, {
    opportunity_id: 101, opportunity_number: "PAR-26-001", title: "Rural mental health research", status: "posted", agency: "National Institutes of Health", close_date: "2026-12-29", link: page(101),
    attachment_text: {position: 0, name: "Announcement.pdf", status: "text", folder: "Full Announcement", url: "https://example.gov/101/0", created: "2026-11-01",
      total_chars: 30_000, offset: 12_000, returned_chars: 500, remaining_chars: 17_500, next_offset: 12_500, text: [...LONG].slice(12_000, 12_500).join("")},
    data_as_of: "2026-12-29",
    notes: ["Characters 12001 through 12500 of 30000; 17500 remain. For the next part, call again with attachment_offset=12500.", LEFT_OUT],
  });
});

test("the first part is whole, with no offset or with 0, and the parts join up to the text", async () => {
  const first = await get({opportunity_id: 101, attachment_index: 0});
  assert.deepEqual(await get({opportunity_id: 101, attachment_index: 0, attachment_offset: 0}), first);
  for (const key of ["attachments", "description", "contact", "eligibility", "award_ceiling"]) assert.ok(key in first, key);
  assert.deepEqual(Object.keys(first.attachment_text), ["position", "name", "status", "total_chars", "offset", "returned_chars", "remaining_chars", "next_offset", "text"]);
  assert.ok(!first.notes.includes(LEFT_OUT));
  let [text, next] = [first.attachment_text.text, first.attachment_text.next_offset];
  while (next !== null) {
    const {attachment_text: part, attachments} = await get({opportunity_number: "par-26-001", attachment_filename: "Announcement.pdf", attachment_offset: next});
    assert.equal(attachments, undefined);
    [text, next] = [text + part.text, part.next_offset];
  }
  assert.equal(text, LONG);
  assert.ok("attachments" in await get({opportunity_id: 101}), "the call the note names gives the record");
});

test("an older version says so, with the newest named; the newest, and a marked-up copy of it, do not", async () => {
  const part = async (attachment_index: number) => get({opportunity_id: 101, attachment_index, attachment_offset: 11}, from(VERSIONS));
  const old = await part(2);
  assert.deepEqual([old.attachment_text.name, old.attachment_text.older_version], ["NOFO.pdf", true]);
  assert.match(old.notes[0], /^This opportunity has more than one version of its announcement\. The newest is the attachment at position 0: NOFO 2\.pdf, added 2026-12-01 and updated 2026-12-05\. /);
  assert.ok(old.attachment_text.text.startsWith(OCR), "what the text says of a page read from an image stays in it");
  const current = await part(0);
  assert.deepEqual([current.attachment_text.updated, current.attachment_text.older_version, current.notes], ["2026-12-05", undefined, [LEFT_OUT]]);
  const marked = await part(1);
  assert.deepEqual([marked.attachment_text.marked_up, marked.notes], [true, [LEFT_OUT]]);
});

test("notes that bear on the text stay: an old file, an expired page, a forecast, attachments that may be behind, a shared name", async () => {
  const expired = await get({opportunity_id: 102, attachment_index: 1, attachment_offset: 3}, from([{opportunity_id: 102, name: "PAR.html", status: "pointer", reason: "points_to_other_site", folder: "Full Announcement"},
    {opportunity_id: 102, name: "Guide", source: "nih_guide", url: "https://grants.nih.gov/par", text: "Expired text.", page_state: "expired"}]));
  assert.equal(expired.attachment_text.page_state, "expired");
  assert.match(expired.notes[0], /^The agency's own page for this announcement \(https:\/\/grants\.nih\.gov\/par\) says it has expired\./);
  const forecast = await get({opportunity_id: 105, attachment_index: 0, attachment_offset: 5});
  assert.deepEqual([forecast.status, forecast.close_date, forecast.estimated_close_date], ["forecasted", null, "2027-04-01"]);
  assert.match(forecast.notes[0], /^This is a forecast, not an open opportunity\./);
  const behind = await get({opportunity_id: 101, attachment_filename: "ANNOUNCEMENT.pdf", attachment_offset: 5}, from(undefined, {daily_file_date: "2026-11-01"}));
  assert.match(behind.notes[0], /^This opportunity was updated on 2026-11-02, and its attachments may not have been read since\./);
  assert.match(behind.notes[1], /^2 attachments of this opportunity have this name, /);
  mock.timers.setTime(NOON + 3 * 86_400_000);
  try {
    assert.match((await get({opportunity_id: 102, attachment_index: 1, attachment_offset: 5})).notes[0], /^This data is out of date: /);
  } finally { mock.timers.setTime(NOON); }
  // About the record's other fields: not here.
  const open = await get({opportunity_id: 103, attachment_index: 0, attachment_offset: 5});
  assert.deepEqual([open.close_date, open.notes], [null, [LEFT_OUT]]);
});

test("past the end, a file without text, and an opportunity without attachments", async () => {
  const past = await get({opportunity_id: 101, attachment_index: 1, attachment_offset: 90_000});
  assert.deepEqual([past.attachment_text.text, past.attachment_text.next_offset, past.attachments], ["", null, undefined]);
  assert.deepEqual(past.notes, ["attachment_offset 90000 is past the end of this attachment, which has 65 characters.", LEFT_OUT]);
  const image = await get({opportunity_id: 101, attachment_index: 2, attachment_offset: 5});
  assert.deepEqual(image.attachment_text, {position: 2, name: "Map.png", status: "skipped", folder: "Other Supporting Documents", url: "https://example.gov/101/2", created: null, reason: "image", text: null});
  assert.deepEqual(image.notes, ["This attachment has no text here: it is an image. Open the original: https://example.gov/101/2", LEFT_OUT]);
  const none = await get({opportunity_id: 106, attachment_index: 0, attachment_offset: 5});
  assert.deepEqual([none.attachment_text, none.attachments], [null, undefined]);
  assert.ok(none.notes.some((text: string) => text.endsWith(`see the Grants.gov page: ${page(106)}`)));
});

test("refusals, and a number several records have, are answered as for a first part", async () => {
  const log = mock.method(console, "log", () => {});
  try {
    const broken = {prepare() { throw new Error("gone"); }, batch() { throw new Error("gone"); }};
    for (const [args, env] of [
      [{opportunity_id: 107, attachment_index: 0}], [{opportunity_id: 108, attachment_filename: "a.pdf"}], [{opportunity_id: 101, attachment_index: 9}], [{opportunity_id: 101, attachment_filename: "nope"}],
      [{opportunity_id: 999, attachment_index: 0}], [{opportunity_id: 101, attachment_index: 0}, {ATTACHMENTS_DB: broken}], [{opportunity_id: 101, attachment_index: 0}, {}],
      [{opportunity_id: 101, attachment_index: 0}, from(undefined, {schema_version: "9"})], [{opportunity_id: 101, attachment_index: 0}, {ATTACHMENTS: buildBucket(undefined, {}, 101)}],
    ] as [Record<string, unknown>, Env?][]) {
      const first = await call(args, env);
      assert.equal(first.isError, true);
      assert.deepEqual(await call({...args, attachment_offset: 5}, env), first, JSON.stringify(args));
    }
  } finally { log.mock.restore(); }
  assert.deepEqual(await call({opportunity_number: "DUP-1", attachment_index: 0, attachment_offset: 5}), await call({opportunity_number: "DUP-1", attachment_index: 0}));
});

test("a later part is the same read from R2, and for a closed opportunity whose attachments are still here", async () => {
  for (const rows of [undefined, VERSIONS]) for (const attachment_index of [0, 1, 2]) {
    const args = {opportunity_id: 101, attachment_index, attachment_offset: 11};
    assert.deepEqual(await get(args, {ATTACHMENTS: buildBucket(buildAttachments(":memory:", rows))}), await get(args, from(rows)));
  }
  const sqlite = buildDatabase();
  addGrant(sqlite, {id: 301, number: "C-1", title: "Closed", post_date: "2026-06-01", close_date: "2026-12-01"});
  const closed = await get({opportunity_id: 301, attachment_index: 0, attachment_offset: 2}, from([{opportunity_id: 301, name: "a", text: "Some text."}]), sqlite);
  assert.deepEqual([closed.status, closed.attachment_text.text, closed.agency], ["closed", "me text.", null]);
});

test("the description says so, and the log counts the note", async () => {
  assert.ok(TOOLS.find(({name}) => name === "get_grant")!.description.includes("the answer gives the attachment_offset of the next one. Parts after the first leave out the rest of the opportunity's record. Attachments are read"));
  const args = {opportunity_id: 101, attachment_index: 0, attachment_offset: 500};
  assert.equal(outcome(JSON.stringify({method: "tools/call", params: {name: "get_grant", arguments: args}}), JSON.stringify({result: await call(args)})), "notes=attachment_more_text,record_left_out;attachment=more");
});
