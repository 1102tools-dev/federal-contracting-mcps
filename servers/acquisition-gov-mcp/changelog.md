# Changelog

## 1.0.37 — 2026-12-27

- "Department of War" (and "DoW") finds the documents Acquisition.gov posts under Defense.

## 1.0.36 — 2026-12-22

- Corrected four more Acquisition.gov deviation links that name files that don't exist (SSA Parts 18 and 39, OSHRC Parts 10 and 34, NLRB Part 6); each now points at the agency's real memo.

## 1.0.35 — 2026-12-21

- Deviation lists correct acquisition.gov's misfiled links: SEC's Part 42 memo (linked through a staging host) is listed under Part 42; USDA Part 42 lists its Part 42 memo instead of the Part 12 memo; SSA Part 43 lists its Part 43 memo instead of a memo that doesn't cover Part 43.
- `get_rfo_agency_deviation` gives the checked effective date for DHS Part 42 and GSA Part 42 Supplement 1, and says "date not stated" when no effective date is found in the pages read.

## 1.0.34 — 2026-12-21

- `get_rfo_part` reads section cites typed with en or em dashes ("6.103–1") and alternates ("52.212-4 Alt I", which returns the base clause, whose text carries the alternate).
- A parent section number ("15.408", "9.104") returns that section, subsections included, instead of "matches multiple headings".
- `get_rfo_agency_deviation` says `text_truncated: true` when the default ten-page window left pages out, and names the page to start from.
- Tool descriptions state the rules the tools enforce (agency or part required, limit 1-250, `max_characters` 1000-40000, `source_id` format, 25-page range).
- Hosted: `list_rfo_agency_deviations` marks PDFs acquisition.gov answers "not found" for as `unavailable`; the off-site (SEC) link warning shows only when the agency filter matches that agency.

## 1.0.33 — 2026-12-20

- Hosted privacy notice says what the local version trades off.

## 1.0.32 — 2026-12-20

- Hosted: privacy notice says Cloudflare keeps a list of public Acquisition.gov document links (refreshed every 6 hours, no searches) to link the right PDF while the 1102tools server is down.

## 1.0.31 — 2026-12-20

- Hosted: while the 1102tools copy is down, lists, deviation links and lookups answer from a saved index of titles and links (refreshed every six hours) without contacting acquisition.gov; only reading a page's text goes live, paced for all users together (30 a minute), with a brief pause if acquisition.gov refuses.

## 1.0.30 — 2026-12-19

- Hosted only (the PyPI package and local installs are unchanged; tools unchanged): when the 1102tools server is down, the hosted server no longer answers "temporarily unavailable". It reads acquisition.gov live and answers every tool the way the copy does, with a note that the answer was read live. The index, part pages and guidance pages are read and parsed exactly as the copy parses them. PDFs (agency deviations and the deviation guidance) aren't read then: the answer gives the document's details and says its text isn't available right now, with the official PDF link.

## 1.0.29 — 2026-12-19

- Releases the 1.0.28 changes below (1.0.28 stopped at its release check and was never published). When a PDF page has both a generic "couldn't be read" warning and a more specific one for the same page, only the specific one is shown.

## 1.0.28 — 2026-12-19 (not published)

- Errors read as plain words with a next step: a wrong or missing argument says which setting and what it accepts; a page Acquisition.gov refused, removed or sent in an unreadable form is described plainly (never with an HTTP code, raw page or parser detail); PDF page warnings no longer name internal error types; an impossible date says so; an unknown tool name says so plainly.

## 1.0.27 — 2026-12-19

- Hosted: calls from the maintainer's own tests and tools are left out of usage counts by a shared secret, not by app name.

## 1.0.26

PDF pages without a usable text layer are no longer reported as complete. The hosted copy reads them from the page image with OCR (pypdfium2 renders, tesseract reads): scans, letters drawn as vector outlines, Type3 fonts with no character map, and print-to-PDF memos whose text layer drops phrases drawn as shapes. OCR'd text is labeled with a parser notice, and the status is partial. The copy's origin server requires OCR and fails the load without it. The PyPI package does not OCR; it reports a page that draws 100 or more letters as shapes as partial, with a warning, instead of complete.

## 1.0.25

Hosted only (the PyPI package and local installs are unchanged; tools unchanged): the Worker replays the handshake from the edge cache keyed by release, answers ping at the edge, checks the Origin's data version, and logs when the Worker and Origin run different releases.

## 1.0.24

Hosted copy only (the PyPI package is unchanged): the copy's parser version now follows the code that parses pages and PDFs, not the package version, so a release that changes only the server or the Worker no longer re-parses every stored PDF from a raw cache that can be up to a week older than the copy.

## 1.0.23

Hosted only (the PyPI package and local installs are unchanged): the Worker answers MCP notifications at the edge, replays the handshake (initialize, tools/list) for each release, keeps serving from the Origin while it rebuilds onto a new release, and caps freshness answers at 60 seconds at the edge.

## 1.0.19

Round 2 P0-P2 audit maintenance release. Hardens HTML/PDF extraction, PDF worker guards, Acquisition.gov Worker tools/routing, D1 loader validation, and shared `_pacing.py`.

## 1.0.18

Silent-error and speed optimization release (Round 12):

- **Speed:** Added a bounded 5-minute in-memory LRU cache for the RFO index, HTML parts, and PDFs (dropping repeat/pagination calls from ~3.6s+ to <10ms), enabled bounded gzip decompression for HTML downloads (cutting Part 52 transfer ~6x), narrowed page-level date scanning to the leading 8 KB, and made `curl` fallback a 5-minute cooldown instead of permanent.
- **Reliability & silent errors:** Failed closed if `.agency-deviations` disappears from the index or if `get_rfo_guidance` HTML receives an unrecognized 200 error/WAF page; checked HTTP status, `Retry-After` rate limits, redirects, and `Content-Type` before reading compressed response bodies; isolated `_has_outlined_text` errors so valid PDF text is never wiped; fixed `"0 selected page(s)"` warnings and `unextractable` status on all-outlined PDFs; fixed 3 PDF date-extraction edge cases (`Oct. 1, 2025`, `Sept. 30, 2025`, non-date lines before letterhead dates, and `EffectiveRelative` overwriting valid explicit dates); matched mixed-case acronyms (`DoD`, `DoE`, `DoI`, `DoS`); ensured upstream/HTML errors raise `ToolError` subclasses visible under MCP SDK 2.3; and restored Python 3.10 compatibility in `http.py`.
- **Hosted & pipeline:** Isolated `2025-11-25` vs. `2026-07-28` edge caches (with 10-min TTL and no caching of error payloads), overlapped exact rate limiting with D1 reads, cut `list_rfo_agency_deviations(part=N)` to 1 D1 round-trip, dropped the unused `headings_key` index, fixed O(N²) `PdfReader` parsing, batched D1 loader/publisher calls, eliminated 4× SHA-256 + 1,480× manifest rewrites on unchanged Origin syncs, enabled HTML conditional GETs, and wired all 8 pipeline test suites into CI.

## 1.0.17

- `get_rfo_part` corrects slightly-off inputs instead of failing: a `max_characters` outside 1000–40000 is moved into range with a warning; section citations such as "15.305(a)(2)", "FAR 15.305", "48 CFR 52.212-4" or "§ 15.305" look up the base section; a section number from another part (part 15, section "52.212-4") reads that part, with a warning; and a part with no RFO page (20 or 21) names the parts that have one. A section that is not in the part is still an error.
- Input errors found while reading a page (a section that isn't there, a bad cursor) now reach the AI app as readable messages under MCP SDK 2.3, which hides other errors. Tool definitions are unchanged.

## 1.0.16

Clearer error messages: when the government's API is down, slow or limiting requests, the message says so and how long to wait, and it no longer shows raw server text. Limits are unchanged. Tools and answers are unchanged.

## 1.0.15 — 2026-10-21

- The PyPI page now links to this server's 1102tools page, and the MCP registry entry lists the hosted endpoint. Tools and answers are unchanged.

## 1.0.14 — 2026-10-11

- Use current PDF revision dates and warn with the official PDF link when outlined text cannot be extracted.

## 1.0.13 — 2026-10-10

- Add a separate raw-file test cache, conditional PDF downloads, offline re-parsing, and parsed-snapshot publishing without changing serving caches.

## 1.0.12 — 2026-10-10

- Fix FAR-prefixed section lookup, agency-name matching, DOE PDF extraction, and HHS/NASA deviation dates and applicability.

## 1.0.11 — 2026-10-11

- Keep input-correction messages (for example "part must be from 1 through 53") visible on MCP SDK 2.3, which otherwise replaces them with a generic "Error executing tool". Answers are unchanged.

## 1.0.10 — 2026-10-10

- Recognize direct line-start effective-date sentences such as DoD’s “Effective February 1, 2026”, without accepting quoted or historical mid-sentence dates.
- Bump snapshot parser format to 4 and make interrupted-load reuse require a current-parser doc ID; retry staged fetch errors even with a zero revalidation budget.

- Recognize explicit GMT/UTC signing timestamps on standalone letterhead date lines. GSA's Part 19 supplement begins with `2/20/2026 | 11:48:46 GMT`; the older attached original must not supply its September 2025 issuance date.
- Add six package regressions for current supplement, original-only ranges, narrative references and malformed timestamps; add Worker and Python/Worker parity cases. Tool definitions remain unchanged.
- Upgrade hosted development tool Wrangler to 4.149.0, removing four high npm audit findings in its development-only dependency chain; Worker typecheck, tests and deployment dry run pass with zero reported vulnerabilities.

## 1.0.9 — 2026-10-10

- Agency deviation dates: "Issued" now counts only as a label at the start of a line. Mid-sentence it is almost always about another document, so about 154 deviations reported the date of a document they quote (most often OMB memo M-25-26, 2025-05-02, or an executive order) as their own. NASA PCD 25-48A (RFO Part 19) now reads 2026-02-20, its letterhead date.
- When no date is labeled, the issuance date is the first date standing alone on its line (the memo letterhead), including dates in capitals or without a comma. Of 1,390 recorded deviation PDFs, 364 gain a date this way; 74 that only had a wrongly quoted date now report none, with the existing "dates not stated" warning.
- The hosted Worker reads the same rule from the D1 snapshot (loader format 3; snapshots from before it still work).

## 1.0.8 — 2026-09-13

- Replace repeated CSS-selector scans with one document walk and reuse full text when no heading is requested. Preserve extraction output, source guards, process isolation and the 40-second parser deadline.
- Address the live Part 52 parser timeout found during post-release verification of 1.0.7. All 236 offline cases pass; a three-run local comparison retained identical output and reduced parsing time by approximately 28 percent. Hosted verification is recorded in testing.md.

## 1.0.7 — 2026-09-13

- Tie each stateless HTTP request to its own MCP lifespan, cancelling underlying tool work on timeouts and disconnects before releasing its slot. Reject GET/DELETE at the local stateless endpoint.
- Isolate HTML parsing in one cancellable child process, with a 40-second wall deadline, Linux 192 MiB address-space / 8 CPU-second limits and an 8 MiB output cap; retain existing HTML input/complexity limits.
- Preserve visible section text across HTML layouts, avoid duplicate headings, retain main content inside an outer form, and prefer primary part headings.
- Preserve PDF page counts in out-of-range errors; normalize PDF heading whitespace and additional explicit date formats.
- Keep usable index entries with explicit warnings when a deviation link is outside the source allowlist; retain the allowlist and warn how to refine truncated searches.
- Preserve full provider Retry-After deadlines while failing fast when a call would wait more than 30 seconds.
- Add 55 independent-review regressions (236 offline cases total); verify real HTTP subprocess cancellation and actual Part 52 responsiveness.
- Keep the HTML child independent of MCP server startup, share one parser memory slot across HTML/PDF, and extend the constrained production-image check to actual Part 52 HTML.
- Normalize agency punctuation/acronym variants; update Smithery and standalone Docker pins to 1.0.7 and validate pin consistency.

## 1.0.6 — 2026-09-13

- Accept the legitimate full Part 52 HTML page by raising the bounded tag limit from 20,000 to 75,000; retain byte, tag-size and nesting limits.
- Add the actual Part 52 snapshot as a full-tool parsing and pagination regression.
- Allow a 30-second isolated PDF deadline within the 55-second hosted request timeout, retaining CPU/memory and content caps; add the actual NSF Part 1 PDF regression.
- Complete 181 offline tests, including at least 20 direct cases per tool.

## 1.0.5 — 2026-09-13

- Fix cached system-curl requests bypassing shared response validation; retain status, MIME, redirect, byte and Retry-After checks on both transports.
- Isolate PDF extraction in a cancellable subprocess with a 10-second deadline, bounded input/output, and Linux memory/CPU limits.
- Bound HTML complexity, decoded PDF streams and extracted metadata; explicitly report encrypted, malformed, partial and unextractable documents.
- Fix section-number matching, selected-content boundaries, issuance-date labels, page-range warnings and wrong-part detection.
- Validate cursors, headings, source IDs and page ranges before unnecessary upstream requests; fail explicitly on an unrecognized source index.
- Expand offline coverage from 23 to 179 passing tests, with P0–P3 cases, real stdio/HTTP smoke checks and serialized live evidence across all five tools.
- Preserve the five-tool interface, three-second upstream completion delay and existing hosted admission limits.

## 1.0.4

Unifies the hosted HTTP wrapper and existing published tool annotations with the
canonical package source. Releases can now build PyPI packages and Cloudflare
images from the same commit, with contract and live version checks.

## 1.0.3

Fixes shared request pacing locks that could remain held when background
executor threads changed. Lock acquisition now uses non-blocking attempts with
async polling, and release stays on the same event-loop thread. This also avoids
abandoned lock acquisitions when a waiting request is cancelled. Pacing intervals
and provider cooldowns are unchanged. Regression coverage includes repeated calls,
upstream errors, cancellation, state-write failures, and cross-process contention.
See [issue #10](https://github.com/1102tools-dev/federal-contracting-mcps/issues/10).

## 1.0.2

Publishes the package under the domain-verified
`com.1102tools/acquisition-gov-mcp` MCP Registry identity and updates
project links to the `1102tools-dev` GitHub repository. No tool behavior
changed.

## 1.0.1

Serializes concurrent same-process requests by API identity before acquiring
the existing cross-process file lock. This preserves configured pacing while
preventing same-process lock contention from deadlocking concurrent calls.

## 1.0.0 — 2026-08-21

- Added five read-only tools for RFO model text, the official agency-deviation index, indexed PDFs, and approved guidance.
- Added host and redirect allowlisting, response limits, shared request pacing, and `Retry-After` preservation.
- Added content hashes, retrieval timestamps, extraction statuses, duplicate preservation, and page-numbered PDF text.
- Added deterministic fixtures, hardening tests, and an opt-in serialized live release gate.
