# eCFR MCP: Testing

574 regression tests: 456 run offline on every release, and 118 call the live eCFR API when you turn them on (plus 61 hosted Worker unit tests in `deploy/ecfr` and 37 loader tests in `tests/test_ecfr_loader.py`).

## What is tested

All 13 tools, called through the MCP pipeline the way Claude or ChatGPT calls them (`mcp.call_tool`), not by calling the Python functions directly. That matters: an early `search_cfr` bug silently dropped every filter and only showed up through the pipeline.

- **Regulation text comes out whole.** Ten real eCFR responses are saved byte for byte (FAR 2.101, 52.212-3, 52.219-9, Subpart 15.3, 2 CFR 200 Appendix VIII, 13 CFR 121.201 and 125.6, HSAR 3052.225-71 and others). Every piece of text must come out exactly once, in order, under the right section, including tables, numbered examples, notes, footnote marks and pending-amendment notices. Long answers must reassemble exactly from their pages.
- **Definitions.** All 253 FAR 2.101 definitions are found by name, including plurals, acronyms, possessives and numbered subtypes (individual surety, corporate surety, cosurety). Terms defined elsewhere in the FAR or DFARS are found too.
- **Current text only.** Search hits that eCFR still lists but that have been superseded or removed are dropped and explained, so repealed text is not served as current.
- **History and comparisons.** Version history is complete and oldest-first, comparisons report sections added or removed, and available pre-2017 text (for example a December 2016 snapshot) can be compared.
- **Input checks and recovery.** Copied citations (`§ 15.305`, `48 C.F.R.`, `DFARS 252.204-7012`, `15.305(a)(2)`), dates, title and chapter conflicts, and agency names. Bad input or a missing snapshot gets a specific message saying how to fix the request.
- **Numbers stay right.** Footnote marks are not fused into numbers (`$34.0 [fn 9]`, not `$34.09`), and scientific notation in tables is kept (`3 × 10^−8 mg/l`).
- **Hosted service.** HTTP transport, response and XML caching, and shared request pacing across processes.

Realistic contracting questions (FAR and DFARS clauses, SBA subcontracting limits, CMMC, labor requirements, agency supplements, version history) were also checked against eCFR's own data before release. Those results are in the [October 10, 2026 release record](../../docs/releases/2026-10-10-content-audit.md).

## How to run the tests

From `servers/ecfr-mcp`:

```sh
uv run pytest                                    # offline suite
ECFR_LIVE_TESTS=1 uv run pytest                  # add live tests (no API key needed)
ECFR_LIVE_TESTS=1 uv run pytest -m live_smoke    # small one-call-per-test live set
```

`MCP_LIVE_TESTS=1` works the same as `ECFR_LIVE_TESTS=1`; both spellings are accepted. Live tests are paced automatically. See [tests/README.md](tests/README.md) for what each test file covers.

## Known limits

- **Current text lags slightly.** eCFR updates daily, typically 1-2 business days after Federal Register publication. "Current" means eCFR's latest snapshot for that title, which can be a few days older than today.
- **Historical availability varies.** Version history starts in 2017, but some sections have older dated text (for example December 2016). Availability depends on title, section and date; there is no single date floor, and an unavailable snapshot returns recovery guidance.
- **Definition fallback is bounded.** When FAR 2.101 does not define a term, `find_far_definition` reads only the first three candidate sections and marks the rest as unread.
- **Images stay links.** Formulas, forms and other graphics appear as `[Image: <link>]` with a warning; they are not turned into text.
- **Large answers are paged.** Each page stays under 64,000 characters as sent. Comparisons too long to send whole keep the changes and leave out the full texts, and say how to read the dated text.
- **Hosted recent changes and corrections can be a day old.** The hosted server answers `find_recent_changes` and `get_corrections` from eCFR's lists saved at least daily. A list over 26 hours old, a `find_recent_changes` question older than the last 365 days, a version eCFR issued after the list was saved, or a chapter filter outside title 48 goes to eCFR live instead. A correction eCFR adds during the day can be missing until the next save.
- **Search limits.** eCFR search stops at 10,000 results. `meta.total_count` and `total_pages` are eCFR's counts of version hits before the current-text check (`meta.total_count_note` says so); `current_check` counts the hits dropped on the page and explains which were superseded or removed.
- **Hosted size limit.** The hosted server sends at most 4 MB of XML per answer. A larger part or subpart can be read by subpart or section; a single section or appendix over 4 MB (50 CFR 17.95, for example) can't be split, so the error says so and points to ecfr.gov or the local package, which pages it.
- **Rate limits.** eCFR does not publish numeric limits. The server paces its own requests (a shared budget of 500 per rolling five minutes, at least 0.6 seconds between starts, two in flight, and a three-second gap for uncached XML) and honors `Retry-After` without automatic retries.
- **Reserved titles.** The server's reserved-title check can lag if eCFR reactivates a title.
- **Not a legal edition.** eCFR is not the official annual CFR. Pending amendment links and editorial notes do not by themselves establish legal effect, and codified text does not establish whether a rule or agency deviation applies to a particular procurement.

## History

### 2026-12-21 Plain Search Headings, Reserved Parts in Structure Tools, Loader Cleanup

The four open eCFR items from the bug list. Answers for text that exists are unchanged apart from the highlight tags.

- **Highlight tags in search headings P3:** `search_cfr` removed eCFR's `<strong>` highlight tags from `full_text_excerpt` but not from `headings` ("Service <strong>Contracting</strong>"). Headings are now plain text the same way (tags dropped, entities decoded, spaces collapsed), in the package and the hosted server; `find_far_definition`'s `heading` for definitions found outside FAR 2.101 too. `hierarchy_headings` carries no tags and is unchanged.
- **Reserved part in structure tools P3:** `get_cfr_structure` and `list_sections_in_part` answered "check the number" for a reserved part (FAR part 20) or a part in a reserved chapter (5101). After eCFR's "not found" they now give the same reserved message as `get_cfr_content` (1.1.31), from the same helper; a part that simply isn't there keeps the old message.
- **Loader compression header P3:** the copy loader relied on its HTTP library to ask for compression, which eCFR requires (406 without it). Every request now names `Accept` and `Accept-Encoding: gzip, deflate` itself.
- **Leftover D1 code P3:** the loader's unused D1 target (`--remote`, `--database-id`, its HTTP client and schema bootstrap) and the multi-request "writing-" version marker it needed are removed; the copy is written in one transaction per write. The hosted server's unused read-replication session and comments that still said D1 are updated. The fallback to ecfr.gov when the origin copy is down is unchanged.
- **Tests:** 5 new Python tests (`test_plain_errors.py`, `test_tools_and_audits.py`), 2 new Worker tests (`test/live.test.ts`) and 1 new loader test (`tests/test_ecfr_loader.py`), all failing before the fix. The loader tests that drove the removed D1 target now run the same checks (row cap, statement size, command line, audit resume, version written last) on the local copy; tests only about D1's HTTP API were removed, as was the Worker's read-session test. Offline Python **456 passed, 118 skipped, 0 failed**; Worker **61 passed**; shared edge **80 passed**; loader **37 passed**; tool contract unchanged (13 definitions); parity 164 cases, 0 unexpected differences, with and without the answer cache.

### 2026-12-21 Copy Refresh and Verify Fail Loudly

Fixes asked for by the owner (origin server copy jobs and its alarm; no tool answer changes).

- **One bad title held back the rest P2:** a title eCFR kept failing on (or whose answer would not parse) stopped `refresh` before every title after it, until it was fixed. Each title now fails on its own: it is listed in `failed_titles`, keeps its stored rows and titles row so the next run tries it again, the titles after it refresh, and the run exits 1 (the unit fails and the alarm mails it). Three titles failing in a row, a 403 or the row cap still stop the run.
- **Quiet skips P3:** `verify` skipped a title whose whole-title XML did not download ("answered 404; skipped") and exited 0; a download that did not parse made every part "mismatched". Both now fail that title (`failed_titles`) and the run, after the other titles. A failed run writes no last-ok stamp (`ecfr-copy-sync.sh`), and after a failed refresh the saved lists are still updated. The alarm now checks the refresh stamp at 8 hours (a refresh skipped for the lock exits 0 with no stamp) and the verify stamp at 50 hours.
- **No check against ecfr.gov P3:** the alarm now reads ecfr.gov's titles.json at most hourly and compares each title's dates with the copy's titles table (read-only); a title behind for 6 hours alerts, ecfr.gov unreachable is a warning, nothing is compared while eCFR imports.
- **Verify noise P3:** parts the whole-title XML parses differently but whose own answer matches the copy (title 4 part 28; title 26 parts 1, 20, 48, 301; 4 of title 7's) were counted as mismatched. `mismatched` now counts only parts whose own `?part=` answer differs from the stored rows; the others are listed as `whole_title_only`.
- **Tests:** 4 new loader tests (`tests/test_ecfr_loader.py`), 2 new shell tests (`tests/test_origin_update_sh.py`) and 3 new alarm tests (`tests/test_origin_copy_health.py`), all failing before the fix. Loader **40 passed**. The loader change reaches the origin server's copy with the next eCFR release (the copy stages the loader from the commit the eCFR container runs).

### 2026-12-21 Reserved, Removed and Too-Large Answers Say So (1.1.31)

P2/P3 fixes asked for by the owner. Answers for text that exists are unchanged; only "not found" messages, one size message, one argument message and two search counts change.

- **Reserved chapters P3:** chapters 51 and 53 of Title 48 answered "not a valid Title 48 chapter". They now say the chapter is reserved and name it; a part numbered in one (5101) says the same without asking eCFR.
- **Reserved parts and sections P3:** a part in a reserved range (FAR parts 20-21) or a section in one (AIDAR 752.7020 in "752.7016-752.7024 [Reserved]") answered "check the number". After eCFR's "not found", the server reads the part's (or, for a Title 48 part, the chapter's) structure and says which reserved entry covers it.
- **Removed sections P3:** a removed section (48 CFR 9904.407, removed 2026-10-01) answered "check the number". It now gives the removal date from the version history and the date to pass to read its last text, and says when its number is now reserved. If those lookups fail, the old message stands.
- **Single section over 4 MB P3 (hosted):** the error told you to narrow with `section=` when the request already was one section. It now says one section can't be split and points to ecfr.gov or the local package (50 CFR 17.95 reads locally in 81 pages).
- **`lookup_far_clause` on another title P3:** a Title 2 cite said "Pass title_number=2", a setting the tool doesn't have. It now points to `get_cfr_content` with `title_number` and the section.
- **Search counts P3:** `older_copies_dropped` counted sections, not dropped hits; it now counts hits. `meta.total_count` stays eCFR's count, now labeled by `meta.total_count_note` when the current-text check runs; the notes say "section(s)" where they count sections.
- **Tests:** 14 new Python tests (`test_plain_errors.py`, `test_tools_and_audits.py`) and 5 new Worker tests (`test/live.test.ts`, `test/worker.test.ts`), all failing before the fix; 4 existing assertions updated to the new wording. Offline Python **451 passed, 118 skipped, 0 failed**; Worker **60 passed**; loader **36 passed**; tool contract unchanged.
- **Parity recording:** the fixture parity run (CI's "eCFR hosted tests") lacked eCFR's answer to the new history lookup after a missing section (15.399) and exited 1; `deploy/ecfr/test/fixture_recording.py` now records it (an empty history, as eCFR answers). Parity: 164 cases, 0 unexpected differences, with and without the answer cache.

### 2026-12-20 Recent Changes and Corrections Without a Live Call

- **Live load:** every hosted `find_recent_changes` and `get_corrections` call read ecfr.gov live. Both now answer from eCFR's version lists (the last 365 days per title) and corrections, saved after each hourly copy refresh and fetched again whenever a title's latest issue date moves or a list is 20 hours old. The answers are the live tool's own (same checks, filters, order, counts, paging, notes and errors). A list over 26 hours old, a `since_date` before the saved window, a version eCFR issued after the list was saved, a chapter filter outside title 48, a reserved or unsaved title, or the outage path goes to eCFR live as before. The origin server's copy check alarms when no lists run has succeeded for 26 hours, so a quiet fallback to live is seen.
- **Search stays live:** `search_cfr` results carry eCFR's own relevance scores, highlighted excerpts and counts, and include past versions unless `current_only` is set, so no local search of the copy can return the same answer. It is not changed. `get_version_history` and `compare_versions` stay live too.
- **Tests:** 7 new Worker tests (`test/lists.test.ts`: answers from the saved file equal the live code byte for byte across 46 argument shapes, 1,000-version paging and the 25,000-version cap; every case the lists can't answer passes to live), 5 new loader tests, 1 new copy-check test; Worker **55 passed**; loader **36 passed**; offline Python **437 passed, 118 skipped, 0 failed**; parity with the Python server: 164 fixture cases, 0 unexpected differences. `deploy/ecfr/scripts/compare-lists.ts` checks 38 cases (`test/lists-cases.json`) against ecfr.gov on demand.

### 2026-12-20 Outage Pace and Government Pushback

- **Outage P1:** with the 1102tools server down, every hosted tool call went straight to ecfr.gov under the same per-person limits as normal. During an outage, calls that go to ecfr.gov are now paced for all users together: 60 a minute, 10 at once, a short wait in line before a plain refusal. Argument errors, edge-cache hits and answers from the 1102tools server do not count, and normal operation is unchanged.
- **Government pushback P2:** a 429 cooled down only one Cloudflare machine and a 403 block not at all. Either now pauses outage calls everywhere (2 minutes after a 403) with a plain message.
- **Tests:** 3 new Worker tests (`test/failover.test.ts`) and 9 new shared edge tests; Worker **48 passed**; shared edge **79 passed**.

### 2026-12-19 Night: Plain-Words Errors (#447)

- **Raw errors P1:** a missing section showed "HTTP 404: Resource not found", six generic causes, the raw API response and the request path. It now names the section, title and date and what to check; argument problems, impossible dates, refusals, unexpected failures and unknown tools read as plain words, with no codes (released 1.1.26).
- **Origin crash:** a crash on the origin server now falls back instead of reaching users.
- **Tests:** 8 new Python (`test_plain_errors.py`) and 2 new Worker tests; offline Python **437 passed, 118 skipped, 0 failed**; Worker **45 passed**; parity with the Python server: 164 fixture cases, 0 unexpected differences (with and without the answer cache).

### 2026-12-19 Evening: Classroom Line, Own-Call Labeling (#430, #443)

- **Classroom bursts:** many users from one network now wait in line instead of being refused (#430, released 1.1.24).
- **Accuracy review:** dates and contents against ecfr.gov: no P0, P1 or P2 found.
- **Usage counts:** our own test calls are kept out of usage counts (#443, released 1.1.25).

### 2026-12-19 Part-by-Part Audit Complete (Titles 49–50)

- **Part-by-part audit:** titles 49 and 50 checked part by part against ecfr.gov: **0 corrections**. This completes the part-by-part audit of all titles.

### 2026-12-19 Overnight Audit and Release (`1.1.23`)

- **Completeness:** all 49 titles' dates match ecfr.gov's titles list.
- **Part-by-part audit resumed** (stalled since Nov 1 at title 21): titles 21–28 at 2026-12-17; title 26 had 5 nodes in 4 parts that differed from eCFR's per-part answer and were rewritten; the rest matched. Further titles continue in later runs.
- **Verify:** first origin-host run (title 40, 379 parts, 0 rows written).
- **Release:** 1.1.23 ships the edge-cache handshake replay, edge ping and data-version check (#412, #413).

### 2026-12-16 Whole-Title `get_cfr_structure` D1 Speed Fix (`06a562f`)

- **Shallow-depth D1 fast path (`deploy/ecfr/src/structure.ts`):** When `get_cfr_structure` is called for a whole title without `depth` (`target === null && depth === null`), fetches all nodes for small titles (`<= 6,000` nodes) or only the top 4 levels plus a fast node/size summary in the same single D1 batch for large titles (`> 6,000` nodes like Titles 48, 26, and 40). Eliminates the wasted 6,001-row D1 scan and 8–18 MB live `ecfr.gov` fallback on both cold misses and warm cache hits (zero schema changes, zero D1 writes).
- **Verification:** Added oversized whole-title D1 regression test in `deploy/ecfr/test/worker.test.ts`. Worker `deploy/ecfr` (`npm test` + `tsc --noEmit`): **36 passed, 0 failed**. Deployed `ecfr-mcp` to production and verified live: Title 48 1,321ms live / 228ms hit → **388ms D1 miss / 97ms D1 hit**; Title 26 1,018ms live / 248ms hit → **269ms D1 miss / 77ms D1 hit**; Title 40 1,660ms live → **1,175ms D1 miss / 124ms D1 hit**; Title 2 → **289ms D1 miss / 67ms D1 hit**.

### 2026-12-16 All-9-MCP Polish Pass (`1.1.17`)

- **Worker HTTP edge polish (`deploy/ecfr/src/worker.ts`):** Added `HEAD` support on `publicDocs` (`/privacy`, `/terms`, `/support`, `/.well-known/*` returning `200` with null body), added `Allow: GET` on `/health` HTTP 405, moved `withinLocalLimit()` after method/body validation (passing `body` on `/mcp` so 405/413 never burn rate tokens and rate-limited JSON-RPC errors preserve `id`), and lowercased the legacy `Content-Type` media-type check (`Application/JSON` → `200` instead of `415`).
- **Verification:** Added Worker edge regression tests in `deploy/ecfr/test/worker.test.ts`. Worker `deploy/ecfr` (`npm test` + `tsc --noEmit`): **35 passed, 0 failed**; offline Python: **429 passed, 118 skipped, 0 failed** (`547` total); `tests/test_ecfr_loader.py`: **31 passed, 0 failed**. Deployed `ecfr-mcp` to production and verified `HEAD /privacy` (200), `POST /health` (405 `Allow: GET`), `Content-Type: Application/JSON` (200), and live `initialize`/`tools/list` (13 tools).

### 2026-12-15 8-MCP Read-Only P0/P1 Sweep (`1.1.17`)

- Audited `deploy/ecfr/src/` (versioned D1 answer cache, pre-forward `LIVE_TOOLS` validation, bounded XML/JSON streaming, pacing queue) and probed all 13 tools live across D1 and live eCFR fallback paths (including historical/future dates, `raw_xml`, string coercion, reserved title rejection, and error-cache bypass).
- **Result:** **0 P0 / 0 P1 confirmed** (`check_hosted_health.py ecfr` ok).

### 2026-12-14 Round 2 P0–P2 Audit Maintenance (`1.1.17`)

- Hardened definitions, live Worker RPC/fallback handling (`deploy/ecfr/src/`), `scripts/load_ecfr.py`, Python 3.10-compatible `_admission.py` timeout handling (synced across `shared/hosted_admission.py` and all 7 hosted packages), and synced `_pacing.py`.
- **Verification:** Offline Python **429 passed, 118 skipped, 0 failed**; Worker `deploy/ecfr` **34 passed, 0 failed**; `tests/test_ecfr_loader.py` **31 passed, 0 failed**; `check_hosted_contract.py ecfr` (13/13 unchanged).

### 2026-12-14 Silent-Error Audit & Fixes
- **Upstream telemetry & `Retry-After` (`deploy/ecfr/src/live.ts`):** Aligned 429, 5xx, timeout, connection, and unreadable-response wording with Python (`"The government's eCFR API ..."` + `HTTP 429`/`HTTP 5xx` + `Retry-After` parsing) so `deploy/shared/edge.ts` classifies them as `upstream_error`; separated unexpected internal JS exceptions from upstream eCFR outages in `callLiveTool`.
- **Edge L1 protocol-era isolation (`deploy/ecfr/src/worker.ts`):** Passed `variant: modern ? "modern" : "legacy"` to `withEdgeCache` so `2026-07-28` and legacy handshake clients never share or poison each other's Edge L1 entries.
- **Rate-limit accounting (`deploy/ecfr/src/worker.ts`, `rpc.ts`):** Prevented double-counting `RATE_COUNTER` (`withinExactLimit`) when a D1-eligible tool throws `Forward` into `withEdgeCache`, and ran `validateArgs` on `LIVE_TOOLS` before charging rate limits.
- **Newer-date forwarding (`deploy/ecfr/src/tools.ts`):** Forwarded explicit `date > D1 up_to_date_as_of` in `nodeText` (`Forward("newer_date")`) so `live.ts` checks `ecfr.gov` before clamping.
- **Definition fallback errors (`server.py`, `live.ts`):** Restricted `_defined_elsewhere` / `definedElsewhere` catch blocks to `SourceNotFoundError` / `NotFoundError` (adding an explicit `"not in force on <date>"` note on 404) so 429/5xx/timeouts propagate.
- **`compare_versions` completeness (`server.py`, `live.ts`):** Replaced stripped-field pointers when `texts_omitted` is true with concise `tables`/`notes`/`examples` before/after counts, added change detection for `citations`, `editorial_notes`, `images`, `authority`, and `source`, serialized the two XML fetches in `live.ts`, and noted when `diffOpcodes` hits its DP cap.
- **`search_cfr(current_only=True)` accuracy (`server.py`, `live.ts`):** Keyed `superseded`, `removed`, and `current_ids` by `(title, identifier)` to prevent cross-title collisions, marked truncated version histories (`complete=False`) and missing `starts_on` as `not checked`, and guarded the secondary Roman-numeral probe so probe failures never clobber a valid 0-result search.
- **Empty XML & 4xx `ToolError` preservation (`server.py`, `live.ts`):** Rejected empty/whitespace-only 200 OK XML responses as unreadable government responses, and raised `UserInputError` (400/406/422) / `GovernmentApiError` (403/429/5xx) in `_raise_for_status` so recovery hints survive `mcp>=2.3`.
- **Validation & entity parity (`server.py`, `tools.ts`, `structure.ts`, `live.ts`, `xml.ts`, `_xml_cache.py`, `_pacing.py`):** Added cited-title checks on `lookup_far_clause` and `get_corrections`, Title 48 chapter checks on `get_cfr_structure`, `get_corrections`, `find_recent_changes`, and separately across `section`/`part`/`subpart` in `get_cfr_content`, inverted date-range rejections in `get_version_history` and `search_cfr`, full HTML4/XML named entity decoding in `xml.ts`, `_fix_entities` before `ET.fromstring` in `_xml_cache.py`, and warning logs on corrupt/unreadable pacing state in `_pacing.py`.
- **Parity harness & `/privacy` (`deploy/ecfr/scripts/parity.py`, `parity-run.ts`, `public-docs.ts`):** Updated `parity.py` / `parity-run.ts` to test the pure Worker (`live.ts` + `xml.ts`) directly against the recording server (plus `--worker-only`), and updated `/privacy` to reflect the pure Cloudflare Worker + D1 architecture.
- **Verification:** `deploy/ecfr` (`npm test`): **30 passed, 0 failed** (`live.test.ts`: 10, `worker.test.ts`: 20); `servers/ecfr-mcp` (`.venv/bin/python -m pytest -q`): **426 passed, 118 skipped, 0 failed**.

Earlier audit rounds, bug-hunt findings and fixes are in this file's git history and in [changelog.md](changelog.md). The earlier note that this file once documented only `ECFR_LIVE_TESTS` (referenced in `tests/test_validation.py`) is also in git history.
