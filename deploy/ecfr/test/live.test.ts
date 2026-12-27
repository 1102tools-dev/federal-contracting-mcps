// Unit tests for direct TypeScript fetch() live eCFR API handlers (src/live.ts)
// and XML-to-text parser (src/xml.ts).
import assert from "node:assert/strict";
import {test} from "node:test";
import {callResult} from "../../shared/edge.ts";
import {callLiveTool, configureLiveGate, makeLiveBackend, upstreamStatusOf, type FetchFn} from "../src/live.ts";
import {find as findDefinitions} from "../src/definitions.ts";
import {makeWorker} from "../src/worker.ts";
import {parseXmlToText, unescapeHtml} from "../src/xml.ts";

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

  // A date after eCFR's newest text compares with the newest text and says so.
  for (const changes_only of [false, true]) {
    const later = (await callLiveTool("compare_versions", {section_id: "15.305", date_before: "2025-01-01", date_after: "2026-11-02", changes_only}, mockFetch) as any).structuredContent;
    assert.equal(later.after.date, "2026-10-29");
    assert.match(later.note, /so this compares with the text as of 2026-10-29, not 2026-11-02\.$/);
  }
  const early = await callLiveTool("compare_versions", {section_id: "15.305", date_before: "2026-10-30", date_after: "2026-11-02"}, mockFetch) as any;
  assert.equal(early.isError, true);
  assert.match(early.content[0].text, /nothing to compare yet/);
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

  const readyDb = {
    prepare: (sql: string) => ({
      bind: () => ({all: async () => ({results: []})}),
      all: async () => ({results: sql.includes("meta") ? [{value: "v1"}] : []}),
    }),
    batch: async (stmts: unknown[]) => stmts.map(() => ({results: []})),
  };
  const worker = makeWorker(makeLiveBackend(mockFetch));
  const env = {DB: readyDb, REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "standalone-sha"} as any;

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

test("429 with Retry-After, 5xx, timeout, and empty XML classify as upstream_error; internal errors classify as tool_error", async () => {
  // 429 with numeric Retry-After
  const fetch429: FetchFn = async () => new Response("rate limited", {status: 429, headers: {"Retry-After": "120"}});
  const res429 = await callLiveTool("get_corrections", {section: "15.305"}, fetch429) as any;
  assert.equal(res429.isError, true);
  assert.match(res429.content[0].text, /The government's eCFR API is limiting requests right now\. This is on the government's side\./);
  assert.match(res429.content[0].text, /Try again in about 2 minutes\./);
  assert.doesNotMatch(res429.content[0].text, /429/);
  assert.equal(upstreamStatusOf.get(res429), 429);
  assert.deepEqual(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result: res429})), {result: "upstream_error", upstream: 429});

  // 503
  const fetch503: FetchFn = async () => new Response("down", {status: 503});
  const res503 = await callLiveTool("get_corrections", {section: "15.305"}, fetch503) as any;
  assert.equal(res503.isError, true);
  assert.match(res503.content[0].text, /The government's eCFR API isn't responding right now \(it answered with an error\)/);
  assert.doesNotMatch(res503.content[0].text, /503/);
  assert.deepEqual(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result: res503}), upstreamStatusOf.get(res503)), {result: "upstream_error", upstream: 503});

  // Timeout
  const fetchTimeout: FetchFn = async () => {
    const err = new Error("aborted");
    err.name = "TimeoutError";
    throw err;
  };
  const resTimeout = await callLiveTool("get_corrections", {section: "15.305"}, fetchTimeout) as any;
  assert.equal(resTimeout.isError, true);
  assert.match(resTimeout.content[0].text, /The government's eCFR API isn't responding right now \(timed out\)/);
  assert.deepEqual(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result: resTimeout})), {result: "upstream_error", upstream: null});

  // Empty 200 OK XML rejected as unreadable government response
  const fetchEmptyXml: FetchFn = async (input) => {
    if (String(input).includes("titles.json")) return jsonResp({titles: [{number: 48, up_to_date_as_of: "2026-10-29", reserved: false}]});
    return xmlResp("   \n  ");
  };
  const resEmpty = await callLiveTool("get_cfr_content", {section: "15.305"}, fetchEmptyXml) as any;
  assert.equal(resEmpty.isError, true);
  assert.match(resEmpty.content[0].text, /The government's eCFR API isn't responding right now \(sent an unreadable response\)/);
  assert.deepEqual(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result: resEmpty})), {result: "upstream_error", upstream: null});

  // Internal JS error is separated from upstream eCFR outage
  const fetchBug: FetchFn = async () => ({status: 200, text: async () => { throw new TypeError("boom"); }} as any);
  const resBug = await callLiveTool("get_corrections", {section: "15.305"}, fetchBug) as any;
  assert.equal(resBug.isError, true);
  assert.equal(resBug.content[0].text, "Error executing tool get_corrections: Something went wrong reading eCFR's answer. Try again; if it keeps happening, check ecfr.gov directly.");
  assert.deepEqual(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result: resBug})), {result: "tool_error", upstream: null});
});

test("find_far_definition fallback propagates 429/503 and notes genuine 404s", async () => {
  const baseFetch = (sectionStatus: number): FetchFn => async (input) => {
    const url = String(input);
    if (url.includes("titles.json")) return jsonResp({titles: [{number: 48, up_to_date_as_of: "2026-10-29", reserved: false}]});
    if (url.includes("section=2.101")) return xmlResp("<DIV8 N='2.101'><HEAD>2.101 Definitions.</HEAD><P>Other term means something else.</P></DIV8>");
    if (url.includes("/api/search/v1/results")) {
      return jsonResp({
        results: [{starts_on: "2026-01-01", hierarchy: {title: "48", chapter: "1", part: "19", section: "19.001"}, headings: {section: "Definitions."}}],
      });
    }
    if (url.includes("section=19.001")) {
      return new Response("err", {status: sectionStatus, headers: sectionStatus === 429 ? {"Retry-After": "60"} : {}});
    }
    return new Response("Not Found", {status: 404});
  };

  // 429 must propagate as an error, not silently return no definition
  const res429 = await callLiveTool("find_far_definition", {term: "widget"}, baseFetch(429)) as any;
  assert.equal(res429.isError, true);
  assert.match(res429.content[0].text, /limiting requests right now/);

  // 404 is tolerated with explicit note
  const res404 = await callLiveTool("find_far_definition", {term: "widget"}, baseFetch(404)) as any;
  assert.equal(res404.isError, false);
  assert.equal(res404.structuredContent.defined_elsewhere[0].note, "not in force on 2026-10-29");
});

test("compare_versions summarizes table/note/example diffs when texts_omitted, detects citations/authority/source, and serializes XML fetches", async () => {
  let inFlight = 0;
  let maxInFlight = 0;
  const mockFetch: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("titles.json")) return jsonResp({titles: [{number: 48, up_to_date_as_of: "2026-10-29", reserved: false}]});
    inFlight++;
    maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise(r => setTimeout(r, 5));
    inFlight--;
    if (url.includes("/2025-01-01/")) {
      return xmlResp("<DIV8 N='15.305'><HEAD>15.305 Eval</HEAD><P>Same.</P><TABLE><TR><TD>Old</TD></TR></TABLE><CITA>[62 FR 1]</CITA></DIV8>");
    }
    return xmlResp("<DIV8 N='15.305'><HEAD>15.305 Eval</HEAD><P>Same.</P><TABLE><TR><TD>New</TD></TR></TABLE><CITA>[90 FR 2]</CITA></DIV8>");
  };

  const res = await callLiveTool("compare_versions", {section_id: "15.305", date_before: "2025-01-01", date_after: "2026-10-29", changes_only: true}, mockFetch) as any;
  assert.equal(res.isError, false);
  assert.equal(maxInFlight, 1, "XML fetches must be serialized, not concurrent");
  const sc = res.structuredContent;
  assert.equal(sc.identical, false);
  assert.equal(sc.texts_omitted, true);
  const tableChange = sc.changes.find((c: any) => c.change === "tables");
  assert.ok(tableChange);
  assert.equal(tableChange.before_count, 1);
  assert.equal(tableChange.after_count, 1);
  assert.ok(!tableChange.detail.includes("compare 'before' and 'after'"));
  assert.match(tableChange.detail, /full texts omitted/);
  const citaChange = sc.changes.find((c: any) => c.change === "citations");
  assert.deepEqual(citaChange, {change: "citations", before: ["[62 FR 1]"], after: ["[90 FR 2]"]});
});

test("search_cfr current_only isolates titles, marks truncated histories and missing starts_on as not checked, and survives Roman probe failure", async () => {
  const mockFetch: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("/api/search/v1/results")) {
      if (url.includes("hierarchy%5Bchapter%5D=II")) return new Response("err", {status: 503});
      if (url.includes("hierarchy%5Bchapter%5D=2")) return jsonResp({results: [], meta: {total_count: 0}});
      return jsonResp({
        results: [
          {starts_on: "2026-01-01", hierarchy: {title: "48", part: "1", section: "1.1"}, headings: {section: "FAR 1.1"}},
          {starts_on: "2020-01-01", hierarchy: {title: "2", part: "1", section: "1.1"}, headings: {section: "2 CFR 1.1"}},
          {starts_on: "", hierarchy: {title: "48", part: "1", section: "1.2"}, headings: {section: "Missing starts_on"}},
          {starts_on: "2026-01-01", hierarchy: {title: "48", part: "99", section: "99.1"}, headings: {section: "Truncated part"}},
        ],
      });
    }
    if (url.includes("title-48") && url.includes("part=1")) {
      return jsonResp({
        content_versions: [
          {identifier: "1.1", date: "2026-01-01", issue_date: "2026-01-01", removed: false},
          {identifier: "1.2", date: "2026-01-01", issue_date: "2026-01-01", removed: false},
        ],
        meta: {total_pages: 1},
      });
    }
    if (url.includes("title-2") && url.includes("part=1")) {
      return jsonResp({
        content_versions: [{identifier: "1.1", date: "2025-01-01", issue_date: "2025-01-01", removed: false}],
        meta: {total_pages: 1},
      });
    }
    if (url.includes("title-48") && url.includes("part=99")) {
      return jsonResp({content_versions: [{identifier: "99.1", date: "2026-01-01"}], meta: {total_pages: 26}});
    }
    return jsonResp({content_versions: [], meta: {total_pages: 1}});
  };

  const res = await callLiveTool("search_cfr", {query: "test"}, mockFetch) as any;
  assert.equal(res.isError, false);
  const sc = res.structuredContent;
  // Title 2 section 1.1 is reported as superseded (not dropped as duplicate of Title 48 section 1.1)
  assert.equal(sc.current_check.superseded.length, 1);
  assert.equal(sc.current_check.superseded[0].section, "1.1");
  assert.equal(sc.current_check.older_copies_dropped, 0);
  // Missing starts_on (1.2) and truncated part (99.1) are both marked not checked
  assert.equal(sc.current_check.not_checked, 2);
  assert.equal(sc.results.filter((r: any) => r.current_check === "not checked").length, 2);

  // Roman-numeral probe 503 does not overwrite valid 0-result search
  const zeroRes = await callLiveTool("search_cfr", {query: "nothing", title: 2, chapter: "2", current_only: false}, mockFetch) as any;
  assert.equal(zeroRes.isError, false);
  assert.deepEqual(zeroRes.structuredContent.results, []);
});

test("live validation catches cited titles, chapter conflicts, and inverted date ranges; xml.ts decodes full HTML4 entities", async () => {
  const unusedFetch: FetchFn = async () => { throw new Error("should not fetch"); };
  assert.match(((await callLiveTool("get_corrections", {section: "2 CFR 200.320"}, unusedFetch) as any).content[0].text), /is in title 2, but title_number is 48/);
  assert.match(((await callLiveTool("lookup_far_clause", {section_id: "2 CFR 200.320"}, unusedFetch) as any).content[0].text), /is in title 2, but lookup_far_clause reads Title 48/);
  assert.match(((await callLiveTool("find_recent_changes", {since_date: "2026-01-01", chapter: "2", part: "15"}, unusedFetch) as any).content[0].text), /15 is in Title 48 chapter 1/);
  assert.match(((await callLiveTool("get_cfr_structure", {title_number: 48, chapter: "1", part: "252"}, unusedFetch) as any).content[0].text), /252 is in Title 48 chapter 2/);
  assert.match(((await callLiveTool("get_cfr_content", {title_number: 48, chapter: "1", part: "252", subpart: "A"}, unusedFetch) as any).content[0].text), /252 is in Title 48 chapter 2/);
  assert.match(((await callLiveTool("get_version_history", {section: "15.305", since_date: "2026-06-01", until_date: "2025-01-01"}, unusedFetch) as any).content[0].text), /since_date \(2026-06-01\) is after until_date \(2025-01-01\)/);
  assert.match(((await callLiveTool("search_cfr", {query: "test", last_modified_after: "2026-06-01", last_modified_before: "2025-01-01"}, unusedFetch) as any).content[0].text), /last_modified_after \(2026-06-01\) is after last_modified_before \(2025-01-01\)/);

  // Full HTML4 named entities in xml.ts
  assert.equal(unescapeHtml("caf&eacute; &dagger; m&sup2; 5&permil; &OElig;"), "caf\u00e9 \u2020 m\u00b2 5\u2030 \u0152");
});

test("ECFR-1: live.ts rejects chapter-only get_cfr_content and oversized raw_xml with streaming cap", async () => {
  const unusedFetch: FetchFn = async () => { throw new Error("should not fetch"); };
  const chapterErr = await callLiveTool("get_cfr_content", {title_number: 48, chapter: "1"}, unusedFetch) as any;
  assert.equal(chapterErr.isError, true);
  assert.match(chapterErr.content[0].text, /cannot return an entire chapter/);

  const hugeFetch: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("/titles.json")) {
      return jsonResp({titles: [{number: 48, up_to_date_as_of: "2026-10-29", reserved: false}]});
    }
    const chunk = new TextEncoder().encode("x".repeat(500_000));
    let count = 0;
    const stream = new ReadableStream({
      pull(controller) {
        if (count++ < 10) controller.enqueue(chunk);
        else controller.close();
      },
    });
    return new Response(stream, {status: 200, headers: {"Content-Type": "application/xml"}});
  };
  const bigRes = await callLiveTool("get_cfr_content", {section: "15.305", raw_xml: true}, hugeFetch) as any;
  assert.equal(bigRes.isError, true);
  // One section can't be narrowed: the message says so instead of "narrow with section=" (2026-12-21).
  assert.match(bigRes.content[0].text, /Section 15\.305 of Title 48 is more than 4 MB of XML/);
  assert.match(bigRes.content[0].text, /https:\/\/www\.ecfr\.gov\/current\/title-48\/section-15\.305/);
  assert.doesNotMatch(bigRes.content[0].text, /Narrow the request to a specific section/);
  const bigPart = await callLiveTool("get_cfr_content", {part: "15", raw_xml: true}, hugeFetch) as any;
  assert.match(bigPart.content[0].text, /exceeds the hosted 4 MB size limit/);
});

// ---------- 2026-12-21: reserved and removed text, other-title clause cites, search counts ----------

/** eCFR 404s every text request; JSON requests answer from `answers` (first URL substring that matches). */
function missingFetch(answers: [string, unknown][]): {fetchFn: FetchFn; urls: string[]} {
  const urls: string[] = [];
  const fetchFn: FetchFn = async (input) => {
    const url = decodeURIComponent(String(input));
    urls.push(url);
    if (url.includes("/titles.json")) return jsonResp({titles: [{number: 48, up_to_date_as_of: "2026-12-17", reserved: false}]});
    if (url.includes("/full/")) return jsonResp({error: "No matching content found."}, 404);
    for (const [needle, body] of answers) if (url.includes(needle)) return body instanceof Response ? body : jsonResp(body);
    return jsonResp({});
  };
  return {fetchFn, urls};
}

const PART_752 = {type: "part", identifier: "752", children: [{type: "subpart", identifier: "752.70", children: [
  {type: "section", identifier: "752.7015", reserved: false},
  {type: "section", identifier: "752.7016-752.7024", label: "752.7016-752.7024 [Reserved]", reserved: true},
  {type: "section", identifier: "752.226-1 - 752.226-3", label: "752.226-1--752.226-3 [Reserved]", reserved: true},
]}]};
const CHAPTER_1 = {type: "chapter", identifier: "1", children: [{type: "subchapter", identifier: "D", children: [
  {type: "part", identifier: "19", reserved: false},
  {type: "part", identifier: "20-21", label: "Parts 20-21 [Reserved]", reserved: true},
]}]};

test("reserved chapters, parts and section ranges say reserved instead of 'not valid' or 'check the number'", async () => {
  const chapter = await callLiveTool("get_cfr_content", {chapter: "51", part: "5101"}, async () => { throw new Error("no fetch"); }) as any;
  assert.match(chapter.content[0].text, /Title 48 chapter 51 \(Department of the Army Acquisition Regulations\) is reserved/);

  const inChapter = missingFetch([]);
  const part5101 = await callLiveTool("get_cfr_content", {part: "5101"}, inChapter.fetchFn) as any;
  assert.equal(part5101.content[0].text, "Error executing tool get_cfr_content: Part 5101 would be in Title 48 chapter 51 "
    + "(Department of the Army Acquisition Regulations), which is reserved: the CFR keeps its number but it has no text.");

  const part = missingFetch([["/structure/2026-12-17/title-48.json?chapter=1", CHAPTER_1]]);
  const part20 = await callLiveTool("get_cfr_content", {part: "20"}, part.fetchFn) as any;
  assert.equal(part20.content[0].text, "Error executing tool get_cfr_content: Part 20 is reserved in Title 48: eCFR lists it under "
    + "'Parts 20-21 [Reserved]', with no text, as of 2026-12-17.");
  assert.equal(upstreamStatusOf.get(part20), 404);

  for (const [section, label] of [["752.7020", "752.7016-752.7024 [Reserved]"], ["752.226-2", "752.226-1--752.226-3 [Reserved]"]]) {
    const {fetchFn} = missingFetch([["/versions/title-48", {content_versions: [], meta: {total_pages: 1}}],
      ["/structure/2026-12-17/title-48.json?part=752", PART_752]]);
    const res = await callLiveTool("lookup_far_clause", {section_id: section}, fetchFn) as any;
    assert.equal(res.content[0].text, `Error executing tool lookup_far_clause: Section ${section} is reserved in Title 48: eCFR lists it under `
      + `'${label}', with no text, as of 2026-12-17.`);
  }
  const outside = missingFetch([["/versions/title-48", {content_versions: [], meta: {total_pages: 1}}],
    ["/structure/2026-12-17/title-48.json?part=752", PART_752]]);
  const res = await callLiveTool("lookup_far_clause", {section_id: "752.7030"}, outside.fetchFn) as any;
  assert.match(res.content[0].text, /Check the number/);
});

test("a removed section says when it was removed and how to read its last text", async () => {
  const history = {content_versions: [
    {identifier: "9904.407", date: "2014-10-17", issue_date: "2017-01-01", removed: false},
    {identifier: "9904.407", date: "2026-09-01", issue_date: "2026-09-01", removed: false},
    {identifier: "9904.407", date: "2026-10-01", issue_date: "2026-10-01", removed: true},
  ], meta: {total_pages: 1}};
  const {fetchFn} = missingFetch([["/versions/title-48", history]]);
  const res = await callLiveTool("lookup_far_clause", {section_id: "9904.407"}, fetchFn) as any;
  assert.equal(res.content[0].text, "Error executing tool lookup_far_clause: Section 9904.407 was removed from Title 48 on 2026-10-01 "
    + "(eCFR's version history). Its last text, dated 2026-09-01, can still be read: pass date='2026-09-30'.");

  const both = missingFetch([["/versions/title-48", {content_versions: [
    {identifier: "752.7020", date: "2016-12-16", issue_date: "2017-01-01", removed: false},
    {identifier: "752.7020", date: "2024-05-22", issue_date: "2024-05-22", removed: true},
  ], meta: {total_pages: 1}}], ["/structure/2026-12-17/title-48.json?part=752", PART_752]]);
  const res2 = await callLiveTool("lookup_far_clause", {section_id: "752.7020"}, both.fetchFn) as any;
  assert.equal(res2.content[0].text, "Error executing tool lookup_far_clause: Section 752.7020 was removed from Title 48 on 2024-05-22 "
    + "(eCFR's version history). Its last text, dated 2016-12-16, can still be read: pass date='2024-05-21'. "
    + "Its number is now reserved: eCFR lists '752.7016-752.7024 [Reserved]'.");

  const down = missingFetch([["/versions/title-48", jsonResp({}, 503)]]);
  const res3 = await callLiveTool("lookup_far_clause", {section_id: "9904.407"}, down.fetchFn) as any;
  assert.match(res3.content[0].text, /Check the number/);
});

test("lookup_far_clause on another title's cite points to get_cfr_content", async () => {
  const res = await callLiveTool("lookup_far_clause", {section_id: "2 CFR 200.331"}, async () => { throw new Error("no fetch"); }) as any;
  assert.equal(res.content[0].text, "Error executing tool lookup_far_clause: section_id='2 CFR 200.331' is in title 2, but "
    + "lookup_far_clause reads Title 48 (the FAR and its supplements) only. Use get_cfr_content with title_number=2 and section='200.331'.");
});

test("search counts say what they count: older copies are hits, total_count is labeled eCFR's", async () => {
  const row = (starts: string) => ({hierarchy: {title: "48", part: "52", section: "52.212-5"}, starts_on: starts, ends_on: null});
  const fetchFn: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("/api/search/v1/results")) {
      return jsonResp({results: [row("2026-03-13"), row("2025-08-27"), row("2024-01-01")], meta: {total_count: 3, total_pages: 1}});
    }
    return jsonResp({content_versions: ["2024-01-01", "2025-08-27", "2026-03-13"].map(date =>
      ({identifier: "52.212-5", part: "52", date, issue_date: date, removed: false})), meta: {total_pages: 1}});
  };
  const res = (await callLiveTool("search_cfr", {query: "anything", title: 48}, fetchFn) as any).structuredContent;
  assert.equal(res.current_check.hits_on_page, 3);
  assert.equal(res.current_check.kept, 1);
  assert.equal(res.current_check.older_copies_dropped, 2);
  assert.equal(res.meta.total_count, 3);
  assert.match(res.meta.total_count_note, /eCFR's counts of matching hits before/);
  const all = (await callLiveTool("search_cfr", {query: "anything", title: 48, current_only: false}, fetchFn) as any).structuredContent;
  assert.equal(all.meta.total_count_note, undefined);
});

test("ECFR-2: onlyCurrent degrades per-part errors to not checked, caps subrequests, and honors 429 cooldown + pacing", async () => {
  let versionCalls = 0;
  const results = Array.from({length: 10}, (_, i) => ({
    hierarchy: {title: 48, part: String(i + 1), section: `${i + 1}.1`},
    starts_on: "2026-01-01",
    full_text_excerpt: `hit ${i}`,
  }));
  const mockFetch: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("/api/search/v1/results")) {
      return jsonResp({results, meta: {total_count: results.length}});
    }
    if (url.includes("/api/versioner/v1/versions/title-48")) {
      versionCalls++;
      if (url.includes("part=1&") || url.endsWith("part=1")) {
        return new Response("server error", {status: 503});
      }
      // Each remaining part claims 3 pages -> without cap, 9*3 = 27 calls; cap must stop at 15.
      return jsonResp({
        content_versions: [{identifier: "2.1", date: "2026-01-01", issue_date: "2026-01-01", removed: false}],
        meta: {total_pages: 3},
      });
    }
    return new Response("Not Found", {status: 404});
  };
  const res = await callLiveTool("search_cfr", {query: "contract"}, mockFetch) as any;
  assert.equal(res.isError, false);
  assert.ok(versionCalls <= 15, `expected <= 15 subrequests, got ${versionCalls}`);
  assert.equal(res.structuredContent.results[0].current_check, "not checked");
  assert.ok(res.structuredContent.current_check.not_checked >= 2);

  // Pacing + 429 cooldown gate
  let nowMs = 1_000_000;
  const sleeps: number[] = [];
  let hits = 0;
  const gatedFetch: FetchFn = async () => {
    hits++;
    if (hits === 2) return new Response("rate limited", {status: 429, headers: {"Retry-After": "120"}});
    return jsonResp({titles: [{number: 48, up_to_date_as_of: "2026-10-29", reserved: false}]});
  };
  configureLiveGate(gatedFetch, {
    minIntervalMs: 250,
    now: () => nowMs,
    sleep: async (ms) => { sleeps.push(ms); nowMs += ms; },
  });
  const ok1 = await callLiveTool("get_latest_date", {title_number: 48}, gatedFetch) as any;
  assert.equal(ok1.isError, false);
  const limited = await callLiveTool("get_latest_date", {title_number: 48}, gatedFetch) as any;
  assert.equal(limited.isError, true);
  assert.match(limited.content[0].text, /limiting requests/);
  assert.deepEqual(sleeps, [250]);
  // During cooldown, third call fails fast without calling fetchFn
  const blocked = await callLiveTool("get_latest_date", {title_number: 48}, gatedFetch) as any;
  assert.equal(blocked.isError, true);
  assert.match(blocked.content[0].text, /limiting requests/);
  assert.equal(hits, 2);
});

test("ECFR-5 & ECFR-6: punctuation-only definitions and search_cfr cited-title + independent chapter validation", async () => {
  const unusedFetch: FetchFn = async () => { throw new Error("should not fetch"); };
  const punct = await callLiveTool("find_far_definition", {term: "---"}, unusedFetch) as any;
  assert.equal(punct.isError, true);
  assert.match(punct.content[0].text, /no words left/);
  assert.deepEqual(findDefinitions(["*Acquisition* means buying.", "Other paragraph."], "---").mentions, []);

  // ECFR-6: invalid adopted cited title 999
  const badTitle = await callLiveTool("search_cfr", {query: "x", section: "999 CFR 200.320"}, unusedFetch) as any;
  assert.equal(badTitle.isError, true);
  assert.match(badTitle.content[0].text, /must be between 1 and 50/);

  // ECFR-6: independent part + section chapter check in Title 48
  const conflict = await callLiveTool("search_cfr", {query: "x", title: 48, chapter: "1", part: "15", section: "252.204-7012"}, unusedFetch) as any;
  assert.equal(conflict.isError, true);
  assert.match(conflict.content[0].text, /252\.204-7012 is in Title 48 chapter 2/);
});

test("errors read as plain words; eCFR's status rides in X-1102tools-Upstream-Status", async () => {
  const titles = jsonResp({titles: [{number: 48, up_to_date_as_of: "2026-12-17", reserved: false}]});
  // A missing section names what, where and when, with what to check; no code, body or request echo.
  const missing: FetchFn = async (input) => String(input).includes("titles.json") ? titles.clone()
    : new Response('{"error":"No matching content found."}', {status: 404});
  const res404 = await callLiveTool("lookup_far_clause", {section_id: "52.999-99"}, missing) as any;
  assert.equal(res404.isError, true);
  assert.match(res404.content[0].text, /^Error executing tool lookup_far_clause: eCFR has no section 52\.999-99 in Title 48 as of 2026-12-17\. Check the number/);
  assert.doesNotMatch(res404.content[0].text, /HTTP|API response|Request sent|No matching content/);
  assert.equal(upstreamStatusOf.get(res404), 404);
  // A block page is the government's side refusing; the 403 goes in the header, which the edge falls back on.
  const blocked: FetchFn = async () => new Response("<html><title>Access Denied</title></html>", {status: 403, headers: {"Content-Type": "text/html"}});
  const backend = makeLiveBackend(blocked);
  const body = new TextEncoder().encode(JSON.stringify({jsonrpc: "2.0", id: 7, method: "tools/call", params: {name: "get_corrections", arguments: {section: "15.305"}}})).buffer as ArrayBuffer;
  const resp = await backend(new Request("https://ecfr.1102tools.com/mcp", {method: "POST"}), body, {});
  assert.equal(resp.headers.get("X-1102tools-Upstream-Status"), "403");
  const answer = await resp.json() as any;
  assert.equal(answer.result.content[0].text, "Error executing tool get_corrections: The government's eCFR API refused this request right now. "
    + "This is on the government's side; try again in a few minutes, or check ecfr.gov.");
  assert.deepEqual(callResult(JSON.stringify(answer), 403), {result: "upstream_error", upstream: 403});
  // A normal answer carries no status header.
  const fine = await makeLiveBackend(async () => jsonResp({ecfr_corrections: []}))(new Request("https://ecfr.1102tools.com/mcp", {method: "POST"}), body, {});
  assert.equal(fine.headers.get("X-1102tools-Upstream-Status"), null);
});

test("argument problems read as plain words, as the Python server words them", async () => {
  const {validationMessage, unknownToolMessage} = await import("../src/args.ts");
  const call = async (name: string, args: Record<string, unknown>) => (await callLiveTool(name, args, async () => jsonResp({})) as any).content[0].text;
  assert.equal(await call("lookup_far_clause", {section_id: "15.305", bogus: 1}),
    "Error executing tool lookup_far_clause: lookup_far_clause doesn't take a setting called 'bogus'. It accepts: chapter, date, page, section_id, section_ids.");
  assert.equal(await call("compare_versions", {section_id: "15.305"}),
    "Error executing tool compare_versions: 'date_before' is required. 'date_after' is required.");
  assert.equal(await call("get_cfr_content", {title_number: "abc", section: "15.305"}),
    "Error executing tool get_cfr_content: 'title_number' must be a whole number (got 'abc').");
  assert.equal(unknownToolMessage("nope"), "There's no tool named 'nope' on this server. Check the tool list for the right name.");
  assert.equal(validationMessage("tool_x", [
    {loc: "part", type: "missing", msg: "Field required", input: {}},
    {loc: "section.str", type: "string_type", msg: "Input should be a valid string", input: 1},
    {loc: "section.int", type: "int_type", msg: "Input should be a valid integer", input: 1},
    {loc: "slugs.1", type: "string_type", msg: "Input should be a valid string", input: 5},
    {loc: "zeta", type: "extra_forbidden", msg: "Extra inputs are not permitted", input: 1},
    {loc: "10", type: "extra_forbidden", msg: "Extra inputs are not permitted", input: 1},
  ], ["section", "part"]), "'part' is required. 'section' must be text or a whole number (got 1). 'slugs' entry 2 must be text (got 5). "
    + "tool_x doesn't take settings called '10', 'zeta'. It accepts: part, section.");
});

// ---------- 2026-12-21 cleanup: plain search headings, reserved parts in structure tools ----------

test("search_cfr and find_far_definition strip eCFR's <strong> highlights from headings, as from excerpts", async () => {
  const hit = {
    starts_on: "2026-01-15",
    full_text_excerpt: "The <strong>contracting officer</strong> shall verify.",
    hierarchy: {title: "48", chapter: "1", part: "37", section: "37.103"},
    hierarchy_headings: {title: "Title 48", part: "Part 37", section: "37.103"},
    headings: {title: "Federal Acquisition Regulations System", subtitle: null, part: "Service <strong>Contracting</strong>",
      section: "<strong>Contracting</strong>  <strong>officer</strong> responsibility &amp; duties."},
  };
  const searchFetch: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("/api/search/v1/results")) return jsonResp({results: [hit], meta: {total_count: 1}});
    throw new Error(`unexpected url: ${url}`);
  };
  const res = await callLiveTool("search_cfr", {query: "contracting officer", current_only: false}, searchFetch) as any;
  assert.equal(res.isError, false);
  const row = res.structuredContent.results[0];
  assert.deepEqual(row.headings, {title: "Federal Acquisition Regulations System", part: "Service Contracting",
    section: "Contracting officer responsibility & duties."});
  assert.deepEqual(row.hierarchy_headings, hit.hierarchy_headings);
  assert.doesNotMatch(res.content[0].text, /<strong>/);

  const defFetch: FetchFn = async (input) => {
    const url = String(input);
    if (url.includes("titles.json")) return jsonResp({titles: [{number: 48, up_to_date_as_of: "2026-10-29", reserved: false}]});
    if (url.includes("section=2.101")) return xmlResp("<DIV8 N='2.101'><HEAD>2.101 Definitions.</HEAD><P>Other term means something else.</P></DIV8>");
    if (url.includes("/api/search/v1/results")) {
      return jsonResp({results: [{starts_on: "2026-01-01", hierarchy: {title: "48", chapter: "1", part: "19", section: "19.001"},
        headings: {section: "<strong>Widget</strong> definitions."}}]});
    }
    return new Response("Not Found", {status: 404});
  };
  const def = await callLiveTool("find_far_definition", {term: "widget"}, defFetch) as any;
  assert.equal(def.isError, false);
  assert.equal(def.structuredContent.defined_elsewhere[0].heading, "Widget definitions.");
});

test("get_cfr_structure and list_sections_in_part say a reserved part is reserved, as get_cfr_content does", async () => {
  const reserved = "Part 20 is reserved in Title 48: eCFR lists it under 'Parts 20-21 [Reserved]', with no text, as of 2026-12-17.";
  /** eCFR 404s the part's own structure; the chapter's structure lists the reserved range. */
  const fetchFor = () => missingFetch([
    ["/structure/2026-12-17/title-48.json?part=20", jsonResp({}, 404)],
    ["/structure/2026-12-17/title-48.json?chapter=1", CHAPTER_1],
  ]).fetchFn;
  const structure = await callLiveTool("get_cfr_structure", {part: "20"}, fetchFor()) as any;
  assert.equal(structure.isError, true);
  assert.equal(structure.content[0].text, `Error executing tool get_cfr_structure: ${reserved}`);
  assert.equal(upstreamStatusOf.get(structure), 404);
  const sections = await callLiveTool("list_sections_in_part", {part_number: "20"}, fetchFor()) as any;
  assert.equal(sections.isError, true);
  assert.equal(sections.content[0].text, `Error executing tool list_sections_in_part: ${reserved}`);

  // A part numbered in a reserved chapter says so without the structure lookup.
  const chapter51 = missingFetch([["/structure/2026-12-17/title-48.json?part=5101", jsonResp({}, 404)]]);
  const army = await callLiveTool("list_sections_in_part", {part_number: "5101"}, chapter51.fetchFn) as any;
  assert.match(army.content[0].text, /Part 5101 would be in Title 48 chapter 51 \(Department of the Army Acquisition Regulations\), which is reserved/);

  // A part that is simply not there keeps eCFR's not-found message.
  const plain = missingFetch([["/structure/2026-12-17/title-48.json?part=99", jsonResp({}, 404)],
    ["/structure/2026-12-17/title-48.json?chapter=1", CHAPTER_1]]);
  const missing = await callLiveTool("get_cfr_structure", {part: "99"}, plain.fetchFn) as any;
  assert.equal(missing.isError, true);
  assert.doesNotMatch(missing.content[0].text, /reserved/);
});
