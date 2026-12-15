# SAM.gov MCP: Testing

1,218 regression tests for the local 20-tool Python package (844 offline on every release, 374 live-gated with your own key), plus **206 Cloudflare Worker tests** (`deploy/sam-gov/test/*.test.ts`) and **114 Origin archive sync, loader, and release-guard tests** (`tests/test_sam_history_sync.py`, `tests/test_sam_loader.py`, `tests/test_release_guards.py`).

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
npm test                       # 206 offline Worker tests (~1.1s)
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
- **Hosted edition coverage:** Serves active SAM.gov notices from D1 alongside a rolling 6-year archived history on the Origin SQLite origin, 90-day active public attachments (PDF, DOCX, XLSX, ZIP with OCR) from R2, and daily in-place edit tracking. External-portal attachments (such as PIEE/NECO/DIBBS) and Login.gov/CUI-restricted files are not included. If the 6-year archive origin is temporarily unavailable, Explorer `scope=both` and live `get_opportunity` calls degrade gracefully to live active notices (`archive_degraded: true`, `Cache-Control: no-store`).
- **Entities and exclusions:** Public-display opt-outs are absent from SAM.gov's public files, so zero matches never proves an entity is unregistered or cleared. Active registration does not prove current SBA certification; check `certificationExitDate`.
- **Source data gaps:** Notices can have blank descriptions, missing work locations, or deadlines without time zones. Estimated and award amounts in notices are not verified obligations; use USAspending for obligation totals.

## History

### 2026-12-15 6-Year Origin Archive Migration, Rounds 1–4 P0/P1 Audits & Graceful Degraded Mode (`0fe3dee`)

- Migrated hosted 6-year archived opportunities to the hardened read-only Origin SQLite origin (`deploy/origin/sam-history/server.py`, `deploy/sam-gov/src/remote-sqlite.ts`) and switched GitHub Actions loads to `--no-history`.
- Completed four read-only P0/P1 audit rounds across Worker code, Explorer API/UI, live production probes, and real-browser Origin-down/recovery simulations. Fixed all confirmed P1s: covering `arch_deadline_posted` (including `department, notice_type, set_aside_code, naics_code`) and `arch_rid_facets` (including `response_deadline`), pre-computed top-15 agency rollups mirrored to active D1 (`archive_explorer_agency_rollups`), immediate `.catch()` on `earlyBundlePromise` in `get_opportunity`, `scope=both` and `scope=active` graceful Origin-down degradation (HTTP 200 live results with `archive_degraded: true` and `Cache-Control: no-store`, plus per-channel `degradedState` in Explorer UI), and clear `HistoryOriginError` MCP guidance.
- **Verification:** Hosted Worker **206 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean); Origin sync/loader/release-guard suites **114 passed, 0 failed**; Round 4 final live sweep confirmed **0 P0 / 0 P1** across 15 heavy multi-filter queries (94ms–2.1s, 22x–55x faster on archived deadline queries) and simulated Origin-down race tests.

### 2026-12-14 Round 2 P0–P2 Audit Maintenance (`1.0.20` / hosted `1.3.17`)

- Synced `_pacing.py` from `shared/federal_api_pacing.py`, hardened hosted Worker tools/alerts/exclusions/Explorer API (`deploy/sam-gov/src/`) and `scripts/load_sam_opportunities.py`, and updated `deploy/sam-gov/tools-contract.json`.
- **Verification:** Offline Python **844 passed, 374 skipped, 0 failed**; Worker **195 passed, 0 failed**; shared `deploy/shared/edge.test.ts` (**43 passed**) green.

### 2026-12-14 Silent-Error Audit & Fixes (Local Round 11 & Hosted `1.3.15`)

- Fixed 9 local silent-error findings (multi-record UEIs and SBA lapsed status in `vendor_responsibility_check`, exclusion truncation/shape guards, empty 200 and Content-Type handling, `agency_keyword` and `zip_code` edge cases, empty UEI/CAGE errors, shared `include_sections` validation, input range guards, and `SET_ASIDE_CODES` parity) with 30 new tests in `tests/test_audit_r11.py`.
- Fixed 10 hosted Worker silent-error findings in `test/silent-error-audit.test.ts` (string-form array filters with `include_archived`, 2–5 digit entity NAICS prefixes, R2 error propagation, `ftsQuery` operator/symbol warnings, capped rollup fallback, hourly cache bucketing, SQL/JS deadline sort alignment, D1 error propagation, `possibleNameMatches` degraded/truncation flags, and `%`/`_` agency wildcard escaping).

Earlier audit rounds and fixes are in this file's git history and in [changelog.md](changelog.md).
