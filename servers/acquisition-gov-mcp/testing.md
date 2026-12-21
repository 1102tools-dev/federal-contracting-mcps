# Acquisition.gov MCP: Testing

377 regression tests for the local 5-tool Python package (374 offline on every release, 3 opt-in live tests), plus **30 hosted Cloudflare Worker tests** (`deploy/acquisition-gov/test/worker.test.ts`), **91 loader/sync/push/OCR guard tests** (`tests/test_acquisition_gov_*.py`), and a **179-case Python/Worker fixture parity suite**.

## What is tested

- **Local 5-tool package (`servers/acquisition-gov-mcp/`):** All 5 tools (`list_rfo_parts`, `get_rfo_part`, `list_rfo_agency_deviations`, `get_rfo_agency_deviation`, `get_rfo_guidance`) called through the MCP pipeline. Covers FAR Overhaul (RFO) HTML parsing, section boundaries, cursor pagination, agency deviation PDF text extraction, outlined/unextractable PDF detection, letterhead issuance and effective date parsing, fail-closed HTML identity checks, gzip streaming bounds, mixed-case agency acronyms (`DoD`, `DoE`, `DoI`), and in-memory TTL caching.
- **Hosted Cloudflare Worker (`deploy/acquisition-gov/`):** D1 snapshot queries, protocol-era edge cache isolation (`2025` handshake vs `2026-07-28` modern), pre-cache header/envelope validation, `X-1102tools-No-Edge-Cache: 1` on PDF extraction errors, `RATE_COUNTER` overlap, and exact `tools-contract.json` schema parity.
- **Snapshot loader, Origin raw cache & publisher (`scripts/*acquisition_gov*`):** Conditional GETs (`ETag`/`Last-Modified`), single-open PDF parsing, parse-timeout transient handling, >20% parse-error abort guard before atomic snapshot switch, orphan pruning, and batched D1 writes.

Earlier October 2026 content audit results are in the [October 10, 2026 release record](../../docs/releases/2026-10-10-content-audit.md).

## How to run the tests

Local Python package (from `servers/acquisition-gov-mcp`):

```sh
uv run pytest                                     # offline suite (374 tests)
ACQUISITION_GOV_LIVE_TESTS=1 uv run pytest        # add opt-in live tests (3 tests)
```

Hosted Worker (from `deploy/acquisition-gov`):

```sh
npx tsc --noEmit && npm test                      # 30 offline Worker tests
```

Loader, sync, push, and parity suites (from repo root):

```sh
uv run pytest tests/test_acquisition_gov_*.py     # 91 tests across all 8 files
python3 deploy/acquisition-gov/scripts/parity.py --cases deploy/acquisition-gov/test/fixture-cases.json
```

## Known limits

- **Daily D1 snapshot (hosted):** Hosted Acquisition.gov serves a daily D1 snapshot of RFO model parts, guidance pages, and agency class deviation PDFs. Freshness is reported in each response.
- **During an outage of the 1102tools server (hosted):** lists, lookups by part, section or deviation, and PDF links answer from a saved list of titles, numbers and links (kept on Cloudflare, refreshed from the copy every six hours, used only while under three days old) and say so with its date; only a page's text is read live from acquisition.gov. PDF text isn't available then, and the answer links the official PDF. With no recent saved list, every answer is read live as before.
- **Agency PDF formatting varies:** Some agency deviation PDFs contain outlined/scanned pages or irregular letterhead layouts; unextractable pages are flagged explicitly rather than silently omitted.
- **Model text vs binding regulation:** RFO model text and agency class deviations are informational references; check your solicitation and agency supplement for binding contract clauses.

## History

### 2026-12-21: Misfiled Deviation Links and Dates (`1.0.35`)

Silent-error fixes. Acquisition.gov's own index misfiles a few deviation links; one small hand-kept file (`deviation_overrides.json`, read by the package and the Worker) corrects them, checked against the memos.

- **SEC Part 42:** the index links SEC's Parts 9 and 42 memo through a staging host, so Part 42 skipped it (31 deviations against acquisition.gov's 32). It is now listed under Part 42 on the real host, with the same `source_id` as under Part 9, and the "link was skipped" warning is gone.
- **USDA Part 42:** the index's Part 42 link points at USDA's Part 12 memo. Part 42 now lists USDA's Part 42 memo, with a note saying acquisition.gov's link points at the Part 12 memo.
- **SSA Part 43:** the index's Part 43 link points at SSA's memo for Parts 14, 19, 25, 32, 37, 41, 42, 47 and 53 (its file name says 43; its subject line doesn't). Part 43 now lists SSA's memo for Parts 6, 11, 18, 39 and 43. The multi-part memo stays under its other parts; SSA's Part 42 entry is a copy of the same memo.
- **Effective dates:** DHS Part 42 had none (now 2025-11-03, from the memo's section 7); GSA Part 42 Supplement 1 took the attached older memo's date (now 2026-11-16, the supplement's date; it is effective immediately). When no effective date is found in the pages read, `get_rfo_agency_deviation` now says "date not stated".
- **Tests:** `tests/test_deviation_overrides.py` (5) and 2 Worker tests (`test/live.test.ts`, `test/worker.test.ts`), all failing before the fix, plus a new parity page. Python **428 passed, 3 skipped**; Worker **65 passed**, `npm run check` clean; loader **106 passed**; parity 182 cases, 0 unexpected differences.

### 2026-12-21: Section Cites, Truncation Flag, Descriptions and Deviation-List Notes (`1.0.34`)

P2/P3 fixes asked for by the owner; input handling and messages only, answers for valid input otherwise unchanged.

- **Section cites P2:** `get_rfo_part` said "not found" for "6.103–1" (en dash) and "52.212-4 Alt I". En and em dashes, non-breaking hyphens and minus signs in a section cite now read as hyphens. An alternate ("Alt I", "Alternate II", "alt. III") returns the base clause, since the RFO pages print alternates inside the clause's text after its end line, with the note "Alternate I of 52.212-4 isn't a separate heading on the RFO model page, so 52.212-4 was returned; where the page has the alternate, it is printed in this text after the end of the clause or provision."
- **Parent sections P2:** "15.408" and "9.104" answered "matches multiple headings" because the number also matched "15.408-1", "15.408-2" and so on. When a section number matches several headings and exactly one is that section itself, that section is returned, subsections included. Checked on 9 saved RFO parts (1, 6, 9, 15, 19, 25, 32, 42, 52): 104 parent numbers that used to fail now answer, the other 1,272 section numbers answer exactly as before, and every en-dash and "Alt I" form answers the same as the plain number.
- **Truncation flag P2:** the default `get_rfo_agency_deviation` call reads 10 pages but said `text_truncated: false` on longer PDFs. It now says `true`, with "Pages 11 through 45 were left out; call again with page_start=11 to read them.", whenever pages past the window were left out without the caller choosing it (no `page_end`, or the extraction cap ending the range early). A range the caller chose is not flagged.
- **Descriptions P3:** each tool description now states the rules the tool enforces: agency or part required and limit 1-250 (deviation list), part 1-53, `max_characters` 1000-40000 clamped with a warning, the section cite forms, `source_id` format and the 25-page range. `deploy/acquisition-gov/tools-contract.json` updated; `scripts/check_hosted_contract.py acquisition-gov` passes.
- **Dead links P3 (hosted):** `list_rfo_agency_deviations` listed PDFs acquisition.gov answers HTTP 404 for (14 PDFs, 15 index entries in the current copy) as ordinary `not_retrieved` links. They are now `text_extraction_status: "unavailable"` with a note, and the list says how many dead links it shows. The local package doesn't fetch PDFs when listing, so it still lists them as `not_retrieved`; reading one gives the plain "doesn't have this page" error.
- **Off-site link warning P3:** the "agency-deviation link was skipped" warning (the SEC link on part 42 points off acquisition.gov) showed on every agency-filtered deviation list. The index now records which agency posted each skipped link, and an agency-filtered list warns only when the filter matches that agency ("SEC", "Securities and Exchange Commission"); a part-42 list still warns. On the saved index, only SEC's list shows it. A hosted copy loaded before this change keeps the old behavior until the next load re-reads the index.
- **Tests:** `tests/test_sweep_input_fixes.py` (24 cases) and 5 Worker tests in `test/worker.test.ts`, all failing before the fix; 3 new parity cases (parent section, en dash, alternate) on a fixture part 12 with subsections. Python **423 passed, 3 skipped**; Worker **63 passed**; shared edge **79 passed**; loader **106 passed**; parity with the Python server: 182 fixture cases, 0 unexpected differences. Released in 1.0.34.

### 2026-12-20: Outage Answers From a Saved Link Index

- **Outage load P2:** with the 1102tools server down, every hosted call (lists, lookups, deviation links) read acquisition.gov live from Cloudflare's shared addresses. Lists, lookups by part, section title or deviation id, parts with no page, sections that aren't there and PDF links now answer from a saved list of titles, numbers and links, with no call to acquisition.gov, and say "The 1102tools copy of Acquisition.gov is unavailable right now, so this answer comes from its saved list of titles, numbers and links as of <date>; acquisition.gov was not contacted." Only reading a page's text (a part, a section, the FAQ or policy page) still goes live, and those calls take the RFO index from the saved list too. A saved list that is missing, unreadable or more than three days old is ignored, and calls are read live as before. Nothing changes while the 1102tools server is up. Not yet released.
- **Tests:** 11 new Worker tests (`test/link-index.test.ts`). The list built from the fixture copy holds every part, card, deviation and section title and no page text; a full-size list from the saved acquisition.gov index (51 parts, 1,589 deviations) is about 1.6 MB. All 95 fixture tool cases answered during an outage match the copy's answers apart from the note (PDF cases give the official link); 80 answer from the list with nothing fetched, and the other 15 fetch only the one page whose text they read. Missing, stale, future-dated and unreadable lists fall back to live reads; refresh failures keep the stored list. Worker **55 passed**; shared edge **70 passed**; offline Python **399 passed, 3 skipped**; loader and update guards **125 passed, 1 skipped**; parity with the Python server: 179 fixture cases, 0 unexpected differences.

### 2026-12-20 Outage Pace and Government Pushback

- **Outage P1:** reading acquisition.gov live during an outage had no limit across users. Those reads are now paced for all users together: 30 calls a minute, 5 at once, a short wait in line before a plain refusal. A call counts once however many pages it reads; a page the server already holds, argument errors, edge-cache hits and answers from the 1102tools server do not count, and normal operation is unchanged.
- **Government pushback P2:** a 429 or a 403 block from acquisition.gov now pauses outage reads (2 minutes after a 403) with a plain message instead of asking again.
- **Tests:** 3 new Worker tests (`test/failover.test.ts`) and 9 new shared edge tests; Worker **47 passed**; shared edge **79 passed**.

### 2026-12-19 Night: Answers During an Outage (`1.0.30`)

- **Outage P1:** with the 1102tools server down, every hosted tool call answered "Acquisition.gov data is temporarily unavailable." The hosted server now reads acquisition.gov live and answers all five tools, with a note that the answer was read live. Agency deviation PDFs and the deviation guidance PDF aren't read then: the answer gives the document's details and says "This document's text isn't available right now. Read the official PDF on Acquisition.gov:" with the link. /health reports the outage as degraded, not down (released 1.0.30).
- **Tests:** 9 new Worker tests (`test/live.test.ts`) and the outage test rewritten (`test/origin.test.ts`). Saved acquisition.gov pages (the index, parts 1, 15 and 52, FAQ, policy and guidance) read live match the copy's reading exactly; all 98 fixture tool cases answered live match the copy's answers (PDF cases give the plain note and link); timeouts, refusals, limits, moved pages, off-site redirects and oversized pages give plain errors. Worker **44 passed**; shared edge **70 passed**; release guards **90 passed**; parity with the Python server: 179 fixture cases, 0 unexpected differences. A simulated origin outage answered from acquisition.gov; the origin server was not taken down.

### 2026-12-19 Night: Plain-Words Errors (#447)

- **Raw errors P2:** stored fetch errors (for example "Acquisition.gov returned HTTP 404: <!DOCTYPE html>...") and PDF warnings naming Python error types were shown as is. They are now reworded when shown (moved, refused, limited, down or unreadable); argument problems, impossible dates and unknown tools read as plain words (released 1.0.29).
- **Tests:** 6 new Python (`test_plain_errors.py`) and 1 new Worker test; offline Python **398 passed, 3 skipped, 0 failed**; Worker **34 passed**; parity with the Python server: 179 fixture cases, 0 unexpected differences.

### 2026-12-19 Evening: Keep Last Good Copy, OCR for Scanned PDFs (#438, #441, #442, #443)

- **Outage overwrite P1:** a passing fetch error (not a 404 or 410) replaced a part's good text with an error; the loader now keeps the last good copy and counts the failure (#438). Test added.
- **Scanned PDFs:** pages that are images now go through OCR on every load; about 400 pages that had no text now do (for example DOE Part 15 and ED Part 15) (#441, released 1.0.26).
- **Usage counts:** our own test calls are kept out of usage counts (#443, released 1.0.27).
- **Unknown tool report:** a user report of "Unknown tool" was not reproduced in 70 calls.

### 2026-12-19 Overnight Audit and Releases (`1.0.24`, `1.0.25`)

- **Stale re-parse P1:** the parser version followed the package version, so an edge-only release forced a full re-parse from old raw files. It now follows a digest of the parsing code (#411). The 09:40 run kept parser `5:7d48cbd37f90` and carried 1,323 PDFs forward.
- **Source gaps:** 14 agency deviation PDFs linked from acquisition.gov return 404 at the source; `get_rfo_agency_deviation` reports the 404.
- **Release 1.0.25:** edge changes (#412, #413). The release check timed out once during the Origin switch, then passed (1.0.25, 5 tools); PyPI publish completed on rerun. Cause not found; watch the next release.

### 2026-12-16 All-9-MCP Polish Pass (`1.0.19`)

- **Worker HTTP edge polish (`deploy/acquisition-gov/src/worker.ts`):** Added `HEAD` support on `publicDocs` (`/privacy`, `/terms`, `/support`, `/.well-known/*` returning `200` with null body), added `Allow: GET` on `/health` HTTP 405, and moved `withinLocalLimit()` after method/body validation (passing `body` on `/mcp` so 405/413 never burn rate tokens and rate-limited JSON-RPC errors preserve `id`).
- **Verification:** Added Worker edge regression tests in `deploy/acquisition-gov/test/worker.test.ts`. Worker `deploy/acquisition-gov` (`npm test` + `tsc --noEmit`): **30 passed, 0 failed**; offline Python: **374 passed, 3 skipped, 0 failed** (`377` total); `tests/test_acquisition_gov_*.py`: **91 passed, 0 failed**. Deployed `acquisition-gov-mcp` to production and verified `HEAD /privacy` (200), `POST /health` (405 `Allow: GET`), and live `initialize`/`tools/list` (5 tools).

### 2026-12-15 8-MCP Read-Only P0/P1 Sweep (`1.0.19`)

- Audited `deploy/acquisition-gov/src/` and probed all 5 hosted tools across 20 live MCP calls (filter combinations, cursor pagination, string-int coercion, invalid dates, 98-page PDF retrieval, and error-cache bypass).
- **Result:** **0 P0 / 0 P1 confirmed** (`check_hosted_health.py acquisition-gov` ok, 114–204ms).

### 2026-12-14 Round 2 P0–P2 Audit Maintenance (`1.0.19`)

- Hardened HTML/PDF/PDF-worker handling (`_html.py`, `_pdf.py`, `_pdf_worker.py`, `server.py`), hosted Worker (`deploy/acquisition-gov/src/tools.ts`, `worker.ts`), `scripts/load_acquisition_gov.py`, and synced `_pacing.py`.
- **Verification:** Offline Python **374 passed, 3 skipped, 0 failed**; Worker **29 passed, 0 failed**; `tests/test_acquisition_gov_loader.py` **29 passed, 0 failed**; `check_hosted_contract.py acquisition-gov` (5/5 unchanged).

### 2026-12-14 Silent-Error & Speed Optimization Audit (`1.0.17+`)

- Added fail-closed HTML index/guidance guards, bounded date-scan windows, single-open PDF parsing (`_extract_pdf_pages_once`), gzip streaming bounds, mixed-case acronym matching, and in-memory TTL caches in the local package (+23 tests, now consolidated in `tests/test_audit_regressions.py`).
- Isolated `2025` vs `2026-07-28` Worker edge caches (600s TTL), blocked caching on `text_extraction_status === "error"`, reduced `list_rfo_agency_deviations(part=N)` to 1 D1 batch, hardened loader parse-timeout/error-rate guards, and expanded CI to all 8 `tests/test_acquisition_gov_*.py` suites (91 tests). Fixture parity: 179 cases, 0 unexpected differences.

### 2026-10-10 Content Audit & Release Verification (`1.0.10`)

- Verified 107 live production calls across all 51 posted RFO model parts, agency deviations, and guidance resources; fixed GSA timestamped letterhead issuance-date parsing and DoD line-start effective-date parsing.

Earlier audit rounds, per-file test inventories, and historical version notes are in this file's git history and in [changelog.md](changelog.md).
