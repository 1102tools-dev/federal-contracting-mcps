# Acquisition.gov Hosted Worker & Pipeline Test Record

## December 14, 2026 — Silent-Error & Speed Optimization Audit

### Verification Summary (All Offline Suites Passing)

| Suite | Command | Result |
| --- | --- | --- |
| Hosted Worker (`deploy/acquisition-gov`) | `npx tsc --noEmit && npm test` | **28 passed, 0 failed** (+6 new tests); `tools-contract.json` verbatim |
| Shared Edge (`deploy/shared`) | `node --test deploy/shared/edge.test.ts` | **37 passed, 0 failed** |
| Local Package (`servers/acquisition-gov-mcp`) | `.venv/bin/python -m pytest -q servers/acquisition-gov-mcp/tests` | **372 passed, 3 skipped** (+23 new tests) |
| Loader / Sync / Push / OCR Guard (`tests/`) | `.venv/bin/python -m pytest -q tests/test_acquisition_gov_*.py` | **91 passed, 0 failed** (+8 new tests across all 8 files) |
| Python / Worker Fixture Parity | `deploy/acquisition-gov/scripts/parity.py --cases deploy/acquisition-gov/test/fixture-cases.json` | **179 cases: 169 identical, 10 documented differences, 0 unexpected differences** |

### Live Production & Corpus Baseline (Observed 2026-12-14, Read-Only)

- **Hosted endpoint (`https://acquisition-gov.1102tools.com`):** D1 snapshot fresh (`retrieved_at: 2026-12-13T09:40:27+00:00`), **51 RFO parts** (20 and 21 reserved/unposted), **1,576 agency-deviation links** across **40 agency labels**, **0 `tool_failed` events** in 7 days.
- **7-day real external traffic (Cloudflare Workers Logs, 440 calls excluding 424 `1102tools` probes; Claude 217, other 125, Codex 61, ChatGPT 37):**
  - `get_rfo_part`: **172** (39.1%) — 159 ok, 7 not_found, 5 tool_error, 1 bad_input
  - `list_rfo_agency_deviations`: **102** (23.2%) — 52 ok, 30 empty (29%), 20 bad_input (20%)
  - `list_rfo_parts`: **71** (16.1%) — 63 ok, 8 bad_input
  - `get_rfo_agency_deviation`: **48** (10.9%) — 45 ok, 2 tool_error, 1 bad_input
  - `get_rfo_guidance`: **20** (4.5%) — 16 ok, 2 not_found, 2 bad_input
  - Unknown tools: **27** (6.1%) — all bad_input
  - **Agency deviations drive 34% of real traffic (150/440 calls).**
- **Live latency baseline:** `/health` RTT **60.6 ms**; edge cache hits **48.5–83.2 ms**; cache misses **123.8–214.9 ms** (18.4% hit rate since `c4d4cce`).
- **Origin `origin-host` raw cache corpus:** **1,480 resources** (1,464 active bodies = **527.2 MB** + 16 upstream 404s): **1,423 agency deviation PDFs** (96.1% of docs / 97.7% of bytes), **53 RFO model parts** (3.6%), **3 guidance resources** (0.2%), **1 index page** (0.1%). Zero non-deviation bloat; keeping all 5 tools and 40 agencies while fixing pipeline waste is the clear recommendation.

### Hosted Worker Fixes & Speed Wins (`deploy/acquisition-gov/`)

- **Edge cache protocol-era isolation & pre-cache validation (`src/worker.ts`, `src/modern.ts`):** Split `modern.ts` into `validateModern()` + `executeModern()`; run all protocol/header/envelope validation (`Accept`, case-insensitive `Content-Type`, JSON parse, `classify()`, and `2026-07-28` `ladder()`/`checkParams()`) **before** `withEdgeCache`; pass `variant: isModern ? MODERN_VERSION : "handshake"`; shortened edge cache TTL from `3600s` to `600s` (10 min) to bound post-snapshot staleness.
- **Never cache PDF extraction errors (`src/worker.ts`, `src/modern.ts`):** Set `X-1102tools-No-Edge-Cache: 1` when `text_extraction_status === "error"` (e.g., `page_start > total`).
- **RFC 9110 case-insensitive `Content-Type` (`src/worker.ts`, `scripts/parity.py`):** Lowercased `Content-Type` media-type check on the handshake path and documented `"content-type uppercase"` in `parity.py` (Python MCP SDK still returns 415).
- **D1 & PDF parity/speed wins (`src/tools.ts`, `schema.sql`):**
  - Overlapped `withinExactLimit` (`RATE_COUNTER` DO RPC) with read-only D1 execution (`Promise.all`) on cache misses.
  - Optimized `list_rfo_agency_deviations(part=N)` (without `agency`) from **2 D1 round-trips to 1 `db.batch`**.
  - Skipped unused `STREAM_END` and `"text"` `STREAM_ROWS` queries when `heading !== null` (and skipped `headings` when `heading === null`).
  - Dropped unused `headings_key` index (`schema.sql`).
  - Guarded `if (empty)` before emitting `"N selected page(s) contained no extractable text."` and preserved explicit `Effective` date when `EffectiveRelative` matches with `issuance === null`.
- **New/updated tests (`deploy/acquisition-gov/test/worker.test.ts`):**
  - Updated `one D1 round trip per call; two for a section, heading or agency filter` (`list_rfo_agency_deviations({part: 10})` pinned to `1` trip).
  - `edge cache isolates 2025 handshake and 2026-07-28 modern eras and validates headers first`
  - `text_extraction_status error sets X-1102tools-No-Edge-Cache and is not cached`
  - `handshake Content-Type check is case-insensitive`
  - `readPdf suppresses '0 selected page(s)' on over_cap and preserves explicit Effective date when issuance is null`
  - `htmlDocument with section skips unused STREAM_END query`
  - `exact RATE_COUNTER limit rejection works when overlapped with D1`

### Scraper, Loader, Publisher & CI Fixes (`scripts/*acquisition_gov*`, `.github/workflows/acquisition-gov-hosted-tests.yml`)

- **D1 Snapshot Loader (`scripts/load_acquisition_gov.py`):**
  - Raised `ParseTimeoutError` on 300s parse timeouts (treated as transient; keeps prior good copy instead of permanently caching a synthetic timeout error in `docs`).
  - Added `parse_errors` and `parse_timeouts` to `Loader.counts`/`status.json` plus a pre-`switch()` guard aborting if >20% of fetched HTML part pages fail to parse.
  - Removed the 25-page truncation cap in `parse_guidance_pdf()`.
  - Fixed O(N²) PDF parsing via `_extract_pdf_pages_once()` (opens `PdfReader` once per PDF instead of N times; passes `extracted_text=text` to `_has_outlined_text()`).
  - Enabled conditional GET (`ETag`/`Last-Modified`) for HTML as well as PDF, metadata-only `Recorder.peek()` on HTTP 304 (eliminating 4× SHA-256 + 3× full disk reads), and pooled `httpx.AsyncClient` with `curl` fallback only on `httpx.RequestError`.
  - Batched D1 `existing_docs` checks (groups of 90) and `sources` inserts (groups of 80).
- **Origin Raw-Cache Sync (`scripts/sync_acquisition_gov_raw_cache.py`, `deploy/acquisition-gov/cache-sync/`):**
  - Switched to metadata-only `cache.peek()` on 304 and batched `manifest.json` flushes every 50 items + commit/`finally`.
  - Recorded previously-cached 404/410 PDFs in `degraded_unavailable`/`degraded_details` without wedging index commits or pruning.
  - Added `cache.prune_orphans()` sweep after successful full sync commits (`orphans_pruned` in `_sync-status.json`).
  - Changed `acquisition-gov-raw-sync.timer` from daily to weekly (`Sun *-*-* 09:30:00 UTC`) and documented journal/`OnFailure=` alerting in `acquisition-gov-raw-sync.service`.
- **Mac D1 Publisher (`scripts/push_acquisition_gov_snapshot.py`):**
  - Batched `existing_docs` checks by 90 and skipped the redundant second full-corpus `all_document_rows()` read when `not new`.
- **CI Coverage (`.github/workflows/acquisition-gov-hosted-tests.yml`):**
  - Expanded CI from 3 to **all 8** `tests/test_acquisition_gov_*.py` suites and added `sync_acquisition_gov_raw_cache.py`, `reparse_and_publish_acquisition_gov.py`, and `check_acquisition_gov_ocr_load.py` to workflow path triggers.
- **New/updated tests (`tests/test_acquisition_gov_loader.py`, `tests/test_acquisition_gov_raw_cache_sync.py`, `tests/test_acquisition_gov_snapshot_push.py`):**
  - `test_conditional_download_falls_back_to_curl_on_httpx_error`
  - `test_parse_pdf_opens_pdf_reader_once_for_multipage_pdf`
  - `test_guidance_pdf_extracts_beyond_25_pages`
  - `test_parse_timeout_treated_as_transient_and_keeps_prior_good_copy`
  - `test_part_parse_error_threshold_aborts_before_switch`
  - `test_previously_cached_404_recorded_as_degraded_without_wedging_index_commit`
  - `test_sync_304_uses_peek_without_reading_body_and_prunes_orphans`
  - `test_publish_skips_redundant_second_read_when_no_new_docs`

### Next-Test Ideas for Future Audits

1. **Post-deploy live checks:** Verify `/health` reports the new `RELEASE_SHA` (not `1f5f8787`), verify `2025-11-25` vs `2026-07-28` cache hits stay isolated in production, and verify `origin-host` is running the updated `sync_acquisition_gov_raw_cache.py` + weekly timer + `OnFailure=` alert unit.
2. **D1 `outlined_missing` parity:** Add `outlined` page tracking to `deploy/acquisition-gov/schema.sql` and `src/tools.ts` so hosted D1 matches local `_pdf.py` (`unextractable` when all selected pages are outlined) and add a Worker parity test.
3. **D1 conditional GETs in GitHub Actions:** Store `etag` and `last_modified` on D1 `sources` so the daily GHA loader sends `If-None-Match`/`If-Modified-Since` directly without a local raw cache (cutting daily GHA bandwidth >95%).
4. **Full-site parity run:** Run `deploy/acquisition-gov/scripts/parity.py` with `test/parity-cases.json` against a fresh full-site recording from `origin-host`.
5. **Sub-agency UX investigation:** Live 7-day logs show a 29% empty rate on `list_rfo_agency_deviations` — test whether callers are querying military departments (Army/Navy/Air Force) or alternate agency names and whether helpful empty-result hints would reduce misses without changing `tools-contract.json`.
