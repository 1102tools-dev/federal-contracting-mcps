# SAM.gov MCP: Testing

1,218 regression tests for the local 20-tool Python package (844 offline on every release, 374 live-gated with your own key), plus **218 Cloudflare Worker tests** (`deploy/sam-gov/test/*.test.ts`) and **118 Origin archive sync, loader, and release-guard tests** (`tests/test_sam_history_sync.py`, `tests/test_sam_loader.py`, `tests/test_release_guards.py`).

## What is tested

- **Local 20-tool package (`servers/sam-gov-mcp/`):** All 20 tools called through the MCP pipeline (`mcp.call_tool`), covering input checks (UEI, CAGE, NAICS, PSC, set-aside, business/SBA codes, date formats and spans, page limits), SAM.gov API quirks (`exclusionName`, `offset` page indexing, 400,000-record Contract Awards ceiling, HTTP 200 error bodies), reps & certs, SBA certification exit dates, credential redaction, and shared pacing.
- **Hosted 6-tool Worker & Explorer (`deploy/sam-gov/`):** In-memory `node:sqlite` tests against production D1 schemas (`schema.sql`, `history-schema.sql`, `entity-schema.sql`, `name-index-schema.sql`, `alerts-schema.sql`) and mock R2/Cache/origin bindings. Covers opportunity search and summaries, covering indexes (`opp_facets`, `opp_rid_facets`, `arch_facets`, `arch_rid_facets`, `arch_deadline_posted`), 6-year Origin archive integration (`remote-sqlite.ts`), graceful Origin-down degraded mode, 90-day R2 attachment gunzip/slicing, entity and exclusion search (trigram index, SBA lapsed status, 1,000-record cap, unfinished refresh fail-closed), answer caching, and nightly email alerts (SES/SNS).
- **Origin archive sync & loaders (`scripts/sync_sam_history_local.py`, `scripts/load_sam_opportunities.py`):** Atomic SQLite index upgrades (`arch_deadline_posted`, `arch_rid_facets`), read-only `set_authorizer()` enforcement in `deploy/origin/sam-history/server.py`, pre-computed top-agency rollups mirrored to D1 `load_status`, and incremental sync/recovery locks.

Earlier October 2026 content audit results are in the [October 10, 2026 release record](../../docs/releases/2026-10-10-content-audit.md).

## How to run the tests

Local Python package (from `servers/sam-gov-mcp`):

```sh
uv run pytest                                                        # offline suite, no key needed (844 tests)
SAM_LIVE_TESTS=1 SAM_API_KEY=your-key uv run pytest                  # add live tests (374 tests)
SAM_LIVE_TESTS=1 SAM_API_KEY=your-key uv run pytest -m live_smoke    # small live anchor set (~10 calls)
```

Hosted Worker (from `deploy/sam-gov`):

```sh
npm run check                  # wrangler types + tsc --noEmit
npm test                       # 218 offline Worker tests (~1.8s)
npm run contract               # verify tools-contract.json parity
```

Origin archive sync & loader suites (from repo root):

```sh
uv run --with pytest --with starlette --with pyyaml pytest tests/test_sam_history_sync.py tests/test_sam_loader.py tests/test_release_guards.py
```

Live Python tests are paced 2–4 seconds apart; a personal key with no SAM role gets about 10 requests a day, so a full live pass needs a federal or system-account key. See [tests/README.md](tests/README.md) and [tests/live_audit/README.md](tests/live_audit/README.md) for local suite details.

## Known limits

- **Local key limits:** From 10 requests a day (non-federal, no SAM role) to 10,000 a day (federal system account). Keys expire every 90 days.
- **Public REST APIs only (local):** OASIS+ and login-required transactional endpoints are not covered. Contract Awards paging stops at 400,000 records; history reaches back to FY1970 (volumes thin before 1980).
- **Hosted edition coverage:** Serves active SAM.gov notices from D1 alongside a rolling 6-year archived history on the Origin SQLite origin, 90-day active public attachments (PDF, DOCX, XLSX, ZIP with OCR) from R2, and 6-year tracked field, description, and version-to-version Silent Edits. External-portal attachments (such as PIEE/NECO/DIBBS) and Login.gov/CUI-restricted files are not included. If the 6-year archive origin is temporarily unavailable, Explorer `scope=both` and live `get_opportunity` calls degrade gracefully to live active notices (`archive_degraded: true`, `Cache-Control: no-store`).
- **Entities and exclusions:** Public-display opt-outs are absent from SAM.gov's public files, so zero matches never proves an entity is unregistered or cleared. Active registration does not prove current SBA certification; check `certificationExitDate`.
- **Source data gaps:** Notices can have blank descriptions, missing work locations, or deadlines without time zones. Estimated and award amounts in notices are not verified obligations; use USAspending for obligation totals.

## History

### 2026-12-16 Wave 6 Full-Feature Archive & Explorer Speed Fixes (`5854d18`, `36554c5`)

- **Live 38-query full-feature sweep & 3-agent audit:** Timed every MCP tool (`search_opportunities`, `get_opportunity`, `summarize_opportunities`, `search_entities`, `search_exclusions`, `get_data_status`) plus Explorer HTTP endpoints. Confirmed active searches, attachments, and entity/exclusion paths were fast (`<500ms`), and isolated all slow calls (`1.6s–4.9s`) and 10s timeouts to 6-year archived queries on the Origin SQLite origin.
- **Part B — Origin archive indexes & cache warm-up (`deploy/sam-gov/history-schema.sql`, `scripts/sync_sam_history_local.py`):** Built `arch_dept_posted` on `archived_opportunities` (covering all 28 canonical departments + date/facet columns) and `chg_dept_detected` on `opportunity_changes` live on `origin-host`, wired both into `ensure_archive_indexes()` / `archive_indexes_need_upgrade()`, and added `warm_archive_cache()` at the end of nightly `sync_once()` to keep hot covering indexes in OS page cache.
- **Part A — Worker & Explorer query optimizations (`deploy/sam-gov/src/tools.ts`, `deploy/sam-gov/src/explorer-api.ts`):**
  1. Added `canonicalDepartment()` for all 28 top-level SAM.gov departments (verified 100.0% match parity on live 6-year archive) so archive searches, summaries, and `/changes` seek `arch_dept_posted` / `chg_dept_detected` via exact `department = ?`.
  2. Combined `COUNT` + `ROWS` into a single `WITH cand AS MATERIALIZED` pass (using `COUNT(_rid)` to satisfy `server.py`'s C-level `set_authorizer()`) for non-canonical agencies (`USACE`, PSC, pop-state), narrowed `USACE` to `office`/`sub_tier`, and reordered cheap date/facet predicates before `LIKE`.
  3. Skipped the uncached `archiveShardInDateRange()` round-trip on single-shard archive deployments, sliced `explorer_overview_rollup.timeline` for month-aligned `posted_month` summaries, batched `get_opportunity` Hop-2 `historyDb` queries while skipping R2 on archived notices, and inlined `LEFT JOIN archived_opportunities` on Explorer `/changes` to eliminate the 2nd sequential Origin round-trip.
- **Verification:** Hosted Worker **218 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**, Origin archive sync/loader/release-guard suites **118 passed** (including `server.py` authorizer tests for `arch_dept_posted`, `chg_dept_detected`, and the single-pass `cand` CTE), and SAM public Python suites **88 passed, 39 subtests passed**. Live verification on `sam.1102tools.com`: `VA` archived 2021+ ~2.5s → **449ms**, `USACE` archived 2022+ ~6.1s → **1.68s**, `USACE`+`TX` pop-state >10s timeout → **936ms**, `summarize_opportunities(posted_month, posted_from=2021-01-01)` 2.76s → **126ms**, `get_opportunity` archived → **121ms**, Explorer `/changes?agency=VA` 1.38s → **285ms**, Explorer `/changes?agency=DOD` (362k rows) → **255ms**, Explorer `/search?scope=archived&agency=VA` → **175ms**, Explorer `/search?scope=both&agency=USACE` ~6.2s → **1.61s**.

### 2026-12-16 Wave 5 Extreme-Path Sweep & `state`+`business` Composite Index Polish (`c0a480d`)

- **Live 29-query extreme sweep:** Tested page 1000 pagination (`CA`, `2X`, `54`, `Z2`, `Reciprocal` exclusions), 4-filter entity combos, Inactive-entity combos, remaining SBA codes (`A0`, `XX`, `JT`, retired `A4`), `Z4`/`Z5`, and 6-year archived opportunities. 22/23 entity and exclusion checks finished `<500ms` with 0 errors.
- **Fix (`deploy/sam-gov/src/entity-tools.ts`):** Removed the leftover `(state && business)` suppression from `selectiveFilter` so `state_code`+`business_type_code`(+`purpose_of_registration`) walks `entities_state_status_name` directly in alphabetical order with 0 temp B-tree.
- **Verification:** Hosted Worker **216 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**, Python public loader/incremental/cost/parity/name-index suites **88 passed, 39 subtests passed**. Live verification on `sam.1102tools.com`: `TX`+`Z1`+`QF` 2.65s → 1.38s, `TX`+`QF` 519ms → 233ms, `VA`+`8W` 195ms, `CA`+`2X` 105ms.

### 2026-12-16 Wave 4 Multi-Filter Entity Speed Fixes (`cb3f967`)

- **Live 38-query deep sweep:** Verified deep pagination (page 50–100), Inactive-entity filters, ampersand/punctuation names (`AT&T`, `B&H`, `L3Harris`, `J.P. Morgan`), and multi-filter exclusion queries all ran `<500ms` (0 queries `>=2s`), and uncovered 3 remaining multi-filter entity bottlenecks.
- **Fixes (`deploy/sam-gov/src/entity-tools.ts`):** Added `sba` to `anyNaicsUseExists` so `any_naics`+`sba` drives from the small SBA index and probes `entity_naics` via `EXISTS`; extended the 15k cardinality probe to broad 2–3 digit `primary_naics` and 2–4 digit `any_naics` paired with `business_type_code` or `purpose_of_registration`; added `purpose` to `hasOtherIndexedFilter` so `name`+`purpose` uses `entities_purpose_status` in a single pass.
- **Verification:** Hosted Worker **216 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**, Python public loader/incremental/cost/parity/name-index suites **88 passed, 39 subtests passed**. Live verification on `sam.1102tools.com`: `any_naics=5415`+`2X` overload → 505ms, `primary_naics=541`+`QF` 1.76s → 639ms, `any_naics=5415`+`A9` 1.82s → 653ms, `any_naics=541512`+`A6` 690ms → 295ms, `solutions`+`Z3` → 327ms.

### 2026-12-16 Wave 3 Live Speed-Sweep & Overload-Cascade Fixes (`a5e314d`)

- **Live 44-query speed sweep & 40-way cache check:** Verified 40 simultaneous identical `search_entities` calls succeed 40/40 in 152ms total via the Cloudflare edge Answer Cache, and surfaced 5 remaining single-user slow paths (including 2 that tripped D1's 10-second resource window and caused cascading errors on subsequent calls).
- **Fixes (`deploy/sam-gov/src/name-matching.ts`, `deploy/sam-gov/src/entity-tools.ts`):**
  1. Tightened 2-character `fastGlobPredicate()` (`"GE Corp"` / `"3M"`) from broad `*g*e*` to adjacent or 1–2 non-alphanumeric separators (`*ge*`, `*g[^a-z0-9]e*`, `*g[^a-z0-9][^a-z0-9]e*`).
  2. Built `sba` and `any_naics` `EXISTS`-vs-`IN` filters dynamically inside `runQuery(indexed)` so unindexed name fallbacks (`"tech"` + `sba="A6"`) drive from the small SBA/NAICS index instead of scanning all 900k entities.
  3. Extended the 15k cardinality probe to 4-digit `any_naics` alone (`"5415"` flips to `EXISTS` on `entities_status_name` instead of materializing a 200k-row `IN` list).
  4. Added an ASCII `instr(lower(col), ?) > 0 AND length(col) > compact.length + 35` fast partial-match path to skip 7-stage `compactSQL()` on obvious long partial matches.
  5. Enabled composite sort-order index use (no `+e.registration_status`, no temp B-tree) for `state_code` + `purpose_of_registration`.
- **Verification:** Hosted Worker **215 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**, Python public loader/incremental/cost/parity/name-index suites **88 passed, 39 subtests passed**. Re-running the exact same 44-query live sweep on `sam.1102tools.com` improved results from 17 `<500ms` / 13 overload errors to **30 `<500ms` / 0 non-name errors** (`tech`+`A6` 4.0s → `<500ms`, `any_naics=5415` 2.1s → `<500ms`, `Z1`+`VA` 1.5s → `<500ms`, `GE Corp` 7.55s → 2.99s, `solutions` 2.78s → 1.88s).

### 2026-12-16 Wave 2 Composite Entity & Exclusion Indexes (`aa3f2d2`)

- **Live D1 index upgrades (`sam-gov-entities`, `deploy/sam-gov/entity-schema.sql`, `scripts/load_sam_public.py`):** Built 3 composite sort-order indexes on `entities` (`entities_state_status_name`, `entities_state_naics`, `entities_purpose_status`, dropping replaced single-column `entities_3_stage_*`) and 5 covering sort-order indexes on `exclusions` (`exclusions_2` with `exclusion_id`, `exclusions_program_name`, `exclusions_class_name`, `exclusions_agency_name`, `exclusions_country_name`, dropping obsolete `exclusions_2_stage_*` and unused `exclusions_4_stage_*`). Total live DDL cost was ~3.55M rows written, keeping monthly usage under the 50M included D1 allowance. Synced `load_sam_public.py:table_sql()` 1:1 with `entity-schema.sql` (including `entities_dba_name` and covering `entities_7 (code, entity_id)` / `entities_8 (kind, code, entity_id)` for fresh builds; live rebuild of the 5.77M-row helper tables deferred until the Jan 7 monthly allowance reset).
- **Entity query simplification (`deploy/sam-gov/src/entity-tools.ts`):** Enabled direct composite sort-order index use (no `+e.registration_status`, no temp B-tree, no cardinality probe) for `state_code`-only, `purpose_of_registration`-only, and `state_code` + exact 6-digit `primary_naics` queries.
- **Verification:** Hosted Worker **214 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**, Python public loader/incremental/cost/parity/name-index suites **88 passed, 39 subtests passed**. Live verification on `sam.1102tools.com`: 8-call cold parallel big-state + NAICS burst finished **8/8 in 105ms total** (83–94ms each), `purpose_of_registration=Z3` dropped from 14.6s → 272ms, `primary_naics=5415` + `state_code=VA` dropped from 2.7s → 171ms, and all exclusion filter checks (`Procurement`, `Vessel`, `DLA`, `HHS`, `USA`, `WY`) ran in 87–284ms.

### 2026-12-16 Wave 1 Entity, Exclusion & Name-Index Audit Fixes (`b92fc03`)

- **Entity search query fixes (`deploy/sam-gov/src/entity-tools.ts`):** Added a fast index-only cardinality probe for single sparse filters (`business_type_code`, 2–3 digit `primary_naics`/`any_naics`, and `state_code`) so 0-row/small sets flip to `selectiveFilter = true` instead of walking all 825k Active rows twice; replaced dual-pass name queries with a single `cand` CTE that binds `indexed.ids` once, evaluates `compactSQL()` once per GLOB survivor, and removes the forced nationwide `INDEXED BY entities_dba_name` scan whenever another indexed filter is present; switched `sba_business_type_code` sorting to a single `json_each` pass + deferred-rowid join so `record_json` is never copied into temp B-trees.
- **Name-matching & typo suggestions (`deploy/sam-gov/src/name-matching.ts`):** Replaced single 3-char FTS5 anchors in `possibleNameMatches` with up to 4 selective multi-trigram anchors (full first word, 5-char prefix/suffix windows, and second word — staying within D1's 5-term compound SELECT cap) and capped `trigramMatch` at 24 evenly spaced terms for 100+ char queries.
- **Exclusion search (`deploy/sam-gov/src/exclusion-tools.ts`):** Enabled binary `exclusions_3 (state)` index seeks for any 2-letter ASCII `state_province` with or without `country="USA"`, combined `total_records` and `active_records` into a single `counts AS MATERIALIZED` pass, and added deferred-rowid sorting.
- **Name-index sync reliability (`scripts/sync_sam_name_index.py`, `.github/workflows/sam-public-load.yml`):** Isolated `entities` and `exclusions` syncs so an `entities` failure still syncs `exclusions` before exiting non-zero, and added a GitHub Actions warning whenever a sync is deferred by the monthly write-budget ceiling.
- **Verification:** Hosted Worker **213 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**, Python public/loader/name-index suites **90 passed, 32 subtests passed**. Live verification on `sam.1102tools.com`: `business_type_code=A3` 13.9s → 315ms, `primary_naics=99` 8.5s → 148ms, `any_naics=99` HTTP 429 overload → 194ms, `state_code=ZZ` 3.84s → 163ms, `state_code=WY` page 20 → 116ms, `sba_business_type_code=A9` 1.92s → 976ms, `exclusions(state_province=WY)` → 80ms, and 5/5 major contractor 1-char typos (`Palantr Technologies`, `Carahsoft Technlogy`, `ManTech Internatonal`, `Lockheed Martn`, `Booz Alen Hamilton`) resolved as #1 suggestion in 246–451ms with `possibleMatchDegraded: null`.

### 2026-12-16 `search_entities` D1 Index-Scan & Error Classification Fixes (`debe955`)

- **Entity search D1 overload fix (`deploy/sam-gov/src/entity-tools.ts`, `deploy/sam-gov/src/index.ts`):** Suppressed the low-selectivity `entities_status_name` index via `+e.registration_status = ?` on selective filtered searches (`uei`, `cage`, `sba`, selective `primary_naics`/`any_naics`, and multi-filter `state` queries) while keeping it unsuppressed for unfiltered discovery and broad single filters; extended deferred-rowid sorting (`SELECT matched_rowid ... LIMIT ? OFFSET ?` joined back to `entities`) to selective non-name queries so temp B-trees skip `record_json`; switched `business_type_code` and driver-backed `any_naics` filters from `IN` list materialization to correlated `EXISTS` primary-key probes (and updated `possibleNameMatches` table qualification to `entities.` so correlated subqueries stay unambiguous); added a brief jittered retry pause (`250–500 ms`) for transient D1 burst errors.
- **Telemetry error-label fix (`deploy/shared/edge.ts`):** Expanded `BAD_INPUT` and `NOT_FOUND` patterns so deliberate `get_opportunity` attachment/validation `ToolError`s (e.g., `attachment_max_chars` without selector, bad `notice_id` format, missing attachment filename) classify as `bad_input` / `not_found` instead of `tool_error`, while keeping real outages and refresh states as `tool_error`.
- **Verification:** Added `EXPLAIN QUERY PLAN` + paging + fuzzy-match regression tests in `deploy/sam-gov/test/entity-tools.test.ts` and label classification tests in `deploy/shared/edge.test.ts`. Hosted Worker **212 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed, 0 failed**, all sibling Worker test suites passed, `tests/test_sam_public_parity.py` **12 passed**, and live verification on `sam.1102tools.com` confirmed 8/8 parallel uncached `search_entities` calls in ~2.05s, `primary_naics=541512` + `state_code=WY` down from ~24.3s to ~269ms, `business_type_code=2X` down from ~7.8s to ~177ms, and `get_opportunity` validation errors logged as `bad_input`.

### 2026-12-16 6-Year Silent Edits Backfill, Rounds 1–3 Audits, Explorer Polish & MCP Polish (`c30a2a1`, `8521e00`, `3d70591`, `24cfef5`)

- **6-Year Silent Edits & Rounds 1–2 Audits (`c30a2a1`):** Backfilled 6 years of version-to-version and in-place diffs on `origin-host` (`601,837` clean rows in `opportunity_changes`, eliminating ~24.5k duplicate/cross-entity/award-to-award rows via agency-scoped `change_group_key()` + `is_placeholder_sol()`). Fixed P0 FTS5 503 timeouts on common keywords (`contract`, `solicitation`, `amendment`, etc.) using deferred-rowid joins against covering index `chg_fts_cover` (`<1s`); added `sub_tier`/`office` to `opportunity_changes` + FTS5; scoped `getOpportunity()` `revision_history` across the solicitation version chain via indexed `UNION`; added `date_from`/`date_to` filtering and `has_more`/`max_window` to `/changes`; fixed `head_last_modified()` (`Range: bytes=0-0` GET instead of 403 `HEAD`), `changes_tracked_since` post-prune update, and `cur.rowcount` logging; fixed direct `?preset=edits` hero stats, `.diff-pre` 440px scrollbox, and out-of-range offset snap-back in Explorer UI.
- **Round 3 Agency Acronym & Copy Polish (`8521e00`):** Added whole-input federal agency acronym expansion (`AGENCY_ACRONYM_MAP` + `expandAgencyTerms()` for 50+ federal acronyms including `DHS`, `USACE` `ENDIST`, `EPA`, `ICE`, `IRS`, `USPS`, `CBP`, `DOJ`, `GSA`, `SBA`, `ED`, `DOC`, `NOAA`) aligned 1:1 with `archiveRollupSpec()` for exact `/overview === /search` parity and zero false substring collisions; updated stale `"in-place"` copy in `tools.ts` + `tools-contract.json` and Explorer FAQ/JSON-LD, strict `isValidYmd()` URL validation, `aac_code`/`cgac` `FIELD_LABELS`, `description_length` `chars` formatting, and 16px mobile filter inputs.
- **Full Explorer & 9-MCP Polish (`3d70591`, `24cfef5`):** Stripped contradictory attachment-unavailable note on `/api/explorer/notice` when `ATTACHMENTS_R2` is configured, formatted `/export.md` award amounts as USD currency, added `notice_type`/`psc_code` export filename slugs, rejected `page_start > page_end` (HTTP 400), added `Allow: GET` on `/health` 405, made `search_entities` (`registration_status`, `purpose_of_registration`) and `search_exclusions` (`classification`, `exclusion_program`) enum filters case-insensitive, and added `Allowed:` parameter lists to `search_exclusions` unknown-argument errors.
- **Verification:** Hosted Worker **211 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean); Origin sync/loader/release-guard suites **117 passed, 0 failed**; live API, MCP, and Playwright desktop/mobile regression sweeps confirmed **0 P0 / 0 P1 / 0 regressions**.

### 2026-12-15 6-Year Origin Archive Migration, Rounds 1–4 P0/P1 Audits & Graceful Degraded Mode (`0fe3dee`)

- Migrated hosted 6-year archived opportunities to the hardened read-only Origin SQLite origin (`deploy/origin/sam-history/server.py`, `deploy/sam-gov/src/remote-sqlite.ts`) and switched GitHub Actions loads to `--no-history`.
- Completed four read-only P0/P1 audit rounds across Worker code, Explorer API/UI, live production probes, and real-browser Origin-down/recovery simulations. Fixed all confirmed P1s: covering `arch_deadline_posted` (including `department, notice_type, set_aside_code, naics_code`) and `arch_rid_facets` (including `response_deadline`), pre-computed top-15 agency rollups mirrored to active D1 (`archive_explorer_agency_rollups`), immediate `.catch()` on `earlyBundlePromise` in `get_opportunity`, `scope=both` and `scope=active` graceful Origin-down degradation (HTTP 200 live results with `archive_degraded: true` and `Cache-Control: no-store`, plus per-channel `degradedState` in Explorer UI), and clear `HistoryOriginError` MCP guidance.
- **Verification:** Hosted Worker **206 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean); Origin sync/loader/release-guard suites **114 passed, 0 failed**; Round 4 final live sweep confirmed **0 P0 / 0 P1** across 15 heavy multi-filter queries (94ms–2.1s, 22x–55x faster on archived deadline queries) and simulated Origin-down race tests.

### 2026-12-14 Round 2 P0–P2 Audit Maintenance (`1.0.20` / hosted `1.3.17`)

- Synced `_pacing.py` from `shared/federal_api_pacing.py`, hardened hosted Worker tools/alerts/exclusions/Explorer API (`deploy/sam-gov/src/`) and `scripts/load_sam_opportunities.py`, and updated `deploy/sam-gov/tools-contract.json`.
- **Verification:** Offline Python **844 passed, 374 skipped, 0 failed**; Worker **195 passed, 0 failed**; shared `deploy/shared/edge.test.ts` (**43 passed**) green.

### 2026-12-14 Silent-Error Audit & Fixes (Local Round 11 & Hosted `1.3.15`)

- Fixed 9 local silent-error findings (multi-record UEIs and SBA lapsed status in `vendor_responsibility_check`, exclusion truncation/shape guards, empty 200 and Content-Type handling, `agency_keyword` and `zip_code` edge cases, empty UEI/CAGE errors, shared `include_sections` validation, input range guards, and `SET_ASIDE_CODES` parity) with 30 new tests (now consolidated in `tests/test_audit_regressions.py`).
- Fixed 10 hosted Worker silent-error findings in `test/silent-error-audit.test.ts` (string-form array filters with `include_archived`, 2–5 digit entity NAICS prefixes, R2 error propagation, `ftsQuery` operator/symbol warnings, capped rollup fallback, hourly cache bucketing, SQL/JS deadline sort alignment, D1 error propagation, `possibleNameMatches` degraded/truncation flags, and `%`/`_` agency wildcard escaping).

Earlier audit rounds and fixes are in this file's git history and in [changelog.md](changelog.md).
