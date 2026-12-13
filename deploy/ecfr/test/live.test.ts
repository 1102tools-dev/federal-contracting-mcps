// Unit tests for direct TypeScript fetch() live eCFR API handlers (src/live.ts)
// and XML-to-text parser (src/xml.ts).
import assert from "node:assert/strict";
import {test} from "node:test";
import {callLiveTool, makeLiveBackend, type FetchFn} from "../src/live.ts";
import {makeWorker} from "../src/worker.ts";
import {parseXmlToText} from "../src/xml.ts";

function jsonResp(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {status, headers: {"Content-Type": "application/json"}});
}

function xmlResp(xml: string, status = 200): Response {
  return new Response(xml, {status, headers: {"Content-Type": "application/xml"}});
}

const SAMPLE_SECTION_XML = `<?xml version="1.0" encoding="UTF-8"?>
<DIV8 N="15.305" TYPE="SECTION" hierarchy_metadata='{"path":"/on/_SUBSTITUTE_DATE_/title-48/section-15.305","citation":"48 CFR 15.305"}'>
  <HEAD>§ 15.305 Proposal evaluation.</HEAD>
  <P>(a) Proposal evaluation is an assessment of the proposal and the offeror's ability to perform the <I>prospective contract</I> successfully.<SU>1</SU></P>
  <NOTE><HED>Note to paragraph (a):</HED><P>See subpart 15.4 for cost analysis.</P></NOTE>
  <TABLE>
    <CAPTION><P>Evaluation Factors</P></CAPTION>
    <TR><TH>Factor</TH><TH>Weight</TH></TR>
    <TR><TD>Technical</TD><TD>High</TD></TR>
  </TABLE>
  <XREF>Link to an amendment published at 91 FR 1234.</XREF>
  <CITA>[62 FR 51230, Sept. 30, 1997]</CITA>
</DIV8>`;

test("parseXmlToText parses sections, italics, footnotes, notes, tables, xrefs, citations and metadata", () => {
  const parsed = parseXmlToText(SAMPLE_SECTION_XML, "2026-10-29");
  assert.equal(parsed.heading, "§ 15.305 Proposal evaluation.");
  assert.equal(parsed.paragraphs[0], "(a) Proposal evaluation is an assessment of the proposal and the offeror's ability to perform the *prospective contract* successfully. [fn 1]");
  assert.equal(parsed.paragraphs[1], "[See note 1: Note to paragraph (a):]");
  assert.equal(parsed.paragraphs[2], "[See table 1: Evaluation Factors]");
  assert.deepEqual(parsed.notes, [{note: 1, label: "Note to paragraph (a):", paragraphs: ["See subpart 15.4 for cost analysis."]}]);
  assert.deepEqual(parsed.tables, [{table: 1, caption: "Evaluation Factors", rows: [["Factor", "Weight"], ["Technical", "High"]]}]);
  assert.deepEqual(parsed.pending_amendments, ["Link to an amendment published at 91 FR 1234."]);
  assert.deepEqual(parsed.citations, ["[62 FR 51230, Sept. 30, 1997]"]);
  assert.equal(parsed.hierarchy_metadata[0].url, "https://www.ecfr.gov/on/2026-10-29/title-48/section-15.305");
  assert.ok(parsed.table_note);
  assert.match(parsed.warning, /^eCFR links an amendment/);
});

test("search_cfr strips HTML excerpts and filters superseded/removed hits when current_only=true", async () => {
  const calls: string[] = [];
  const mockFetch: FetchFn = async (input) => {
    const url = String(input);
    calls.push(url);
    if (url.includes("/api/search/v1/results")) {
      return jsonResp({
        results: [
          {
            starts_on: "2026-01-15",
            full_text_excerpt: "The <strong>contracting officer</strong> shall &amp; verify.",
            hierarchy: {title: "48", chapter: "1", part: "15", section: "15.305", subtitle: null},
            headings: {section: "Proposal evaluation.", subtitle: null},
          },
          {
            starts_on: "2020-01-01",
            full_text_excerpt: "Old text for <em>removed</em> section.",
            hierarchy: {title: "48", chapter: "1", part: "15", section: "15.999"},
            headings: {section: "Removed."},
          },
        ],
        meta: {total_count: 2},
      });
    }
    if (url.includes("/api/versioner/v1/versions/title-48")) {
      return jsonResp({
        content_versions: [
          {identifier: "15.305", date: "2026-01-15", issue_date: "2026-01-15", removed: false, substantive: true},
          {identifier: "15.999", date: "2025-05-01", issue_date: "2025-05-01", removed: true, substantive: true},
        ],
        meta: {total_pages: 1},
      });
    }
    throw new Error(`unexpected url: ${url}`);
  };

  const res = await callLiveTool("search_cfr", {query: "contracting officer", part: "15"}, mockFetch) as any;
  assert.equal(res.isError, false);
  const sc = res.structuredContent;
  assert.equal(sc.results.length, 1);
  assert.equal(sc.results[0].full_text_excerpt, "The contracting officer shall & verify.");
  assert.equal(sc.results[0].hierarchy.subtitle, undefined);
  assert.equal(sc.title_assumed, "48 (no title was given; pass title= to search another title)");
  assert.equal(sc.current_check.kept, 1);
  assert.equal(sc.current_check.removed.length, 1);
  assert.equal(sc.current_check.removed[0].section, "15.999");
  assert.equal(calls.length, 2);
});

test("get_version_history, find_recent_changes, and get_corrections format live eCFR responses", async () => {
  const mockFetch: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("/api/versioner/v1/versions/title-48")) {
      return jsonResp({
        content_versions: [
          {title: "48", identifier: "15.305", name: "15.305   Proposal evaluation.", type: "section", part: "15", subpart: "15.3", date: "2026-02-01", amendment_date: "2026-02-01", issue_date: "2026-02-02", substantive: true, removed: false},
          {title: "48", identifier: "15.305", name: "15.305 Proposal evaluation.", type: "section", part: "15", subpart: "15.3", date: "2025-01-01", amendment_date: "2025-01-01", issue_date: "2025-01-02", substantive: false, removed: false},
        ],
        meta: {total_pages: 1, latest_amendment_date: "2026-02-01", latest_issue_date: "2026-02-02"},
      });
    }
    if (url.includes("/api/admin/v1/corrections.json")) {
      return jsonResp({
        ecfr_corrections: [
          {year: 2024, error_corrected: "2024-03-10", position: 1, cfr_references: [{hierarchy: {chapter: "1", part: "15", section: "15.305"}}]},
          {year: 2026, error_corrected: "2026-05-01", position: 2, cfr_references: [{hierarchy: {chapter: "1", part: "15", section: "15.305"}}]},
        ],
      });
    }
    throw new Error(`unexpected url: ${url}`);
  };

  const vh = (await callLiveTool("get_version_history", {section: "15.305", since_date: "2026-01-01"}, mockFetch) as any).structuredContent;
  assert.equal(vh.total_count, 1);
  assert.equal(vh.total_before_date_filter, 2);
  assert.equal(vh.content_versions[0].name, "15.305 Proposal evaluation.");
  assert.equal(vh.content_versions[0].title, undefined);

  const rc = (await callLiveTool("find_recent_changes", {since_date: "2025-01-01", chapter: "1"}, mockFetch) as any).structuredContent;
  assert.equal(rc.total_count, 2);
  assert.equal(rc.changes[0].change, "amended");
  assert.equal(rc.changes[1].change, "re-issued, no text change");
  assert.deepEqual(rc.summary, {amended: 1, removed: 0, "re-issued, no text change": 1});

  const corr = (await callLiveTool("get_corrections", {section: "15.305"}, mockFetch) as any).structuredContent;
  assert.equal(corr.count_returned, 2);
  assert.equal(corr.corrections[0].error_corrected, "2026-05-01");
});

test("compare_versions diffs two snapshots and supports changes_only", async () => {
  const mockFetch: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("/api/versioner/v1/titles.json")) {
      return jsonResp({titles: [{number: 48, name: "Federal Acquisition Regulations System", up_to_date_as_of: "2026-10-29", reserved: false}]});
    }
    if (url.includes("/2025-01-01/")) {
      return xmlResp("<DIV8 N='15.305'><HEAD>§ 15.305 Proposal evaluation.</HEAD><P>(a) Old text.</P><P>(b) Same.</P></DIV8>");
    }
    if (url.includes("/2026-10-29/")) {
      return xmlResp("<DIV8 N='15.305'><HEAD>§ 15.305 Proposal evaluation.</HEAD><P>(a) New text.</P><P>(b) Same.</P></DIV8>");
    }
    throw new Error(`unexpected url: ${url}`);
  };

  const diff = (await callLiveTool("compare_versions", {section_id: "15.305", date_before: "2025-01-01", date_after: "2026-10-29"}, mockFetch) as any).structuredContent;
  assert.equal(diff.identical, false);
  assert.equal(diff.change_count, 1);
  assert.deepEqual(diff.changes[0], {change: "changed", before_paragraph: 1, after_paragraph: 1, before: ["(a) Old text."], after: ["(a) New text."]});

  const shortDiff = (await callLiveTool("compare_versions", {section_id: "15.305", date_before: "2025-01-01", date_after: "2026-10-29", changes_only: true}, mockFetch) as any).structuredContent;
  assert.equal(shortDiff.texts_omitted, true);
  assert.equal(shortDiff.before.paragraphs, undefined);
});

test("historical get_cfr_content, raw_xml, and /health work standalone without Origin or Containers", async () => {
  const mockFetch: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("/api/versioner/v1/titles.json")) {
      return jsonResp({titles: [{number: 48, up_to_date_as_of: "2026-10-29", reserved: false}]});
    }
    if (url.includes("/api/versioner/v1/full/2025-06-01/title-48.xml")) {
      return xmlResp(SAMPLE_SECTION_XML);
    }
    return new Response("Not Found", {status: 404});
  };

  const emptyDb = {
    prepare: () => ({bind: () => ({all: async () => ({results: []})}), all: async () => ({results: []})}),
    batch: async (stmts: unknown[]) => stmts.map(() => ({results: []})),
  };
  const worker = makeWorker(makeLiveBackend(mockFetch));
  const env = {DB: emptyDb, REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "standalone-sha"} as any;

  // /health answered directly with X-1102tools-Backend: d1
  const health = await worker.fetch(new Request("https://ecfr.1102tools.com/health"), env);
  assert.equal(health.status, 200);
  assert.equal(health.headers.get("X-1102tools-Backend"), "d1");
  const healthJson = await health.json() as any;
  assert.equal(healthJson.status, "ok");
  assert.equal(healthJson.tools, 13);
  assert.equal(healthJson.release_sha, "standalone-sha");

  // Historical raw_xml call goes directly to ecfr.gov via makeLiveBackend
  const req = new Request("https://ecfr.1102tools.com/mcp", {
    method: "POST",
    headers: {"Content-Type": "application/json", Accept: "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_cfr_content", arguments: {section: "15.305", date: "2025-06-01", raw_xml: true}}}),
  });
  const resp = await worker.fetch(req, env);
  assert.equal(resp.status, 200);
  assert.equal(resp.headers.get("X-1102tools-Backend"), "live");
  const body = await resp.json() as any;
  assert.equal(body.result.isError, false);
  assert.equal(body.result.structuredContent.date, "2025-06-01");
  assert.ok(body.result.structuredContent.xml.includes("Proposal evaluation."));
});
