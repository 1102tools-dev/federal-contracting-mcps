# SAM.gov Hosted Worker: Testing

185 offline tests across 11 files in `test/`, running against in-memory `node:sqlite` with the production D1 schemas (`schema.sql`, `history-schema.sql`, `entity-schema.sql`, `name-index-schema.sql`, `alerts-schema.sql`) and mock R2/Cache bindings.

For the 20-tool local Python package and its live SAM.gov API suite, see [../../servers/sam-gov-mcp/testing.md](../../servers/sam-gov-mcp/testing.md).

## How to run

From `deploy/sam-gov`:

```sh
node --test "test/*.test.ts"   # 185 offline tests (~0.6s)
npx tsc --noEmit               # TypeScript check
```

## Test suite map

| File | Coverage |
|---|---|
| `test/tools.test.ts` | Opportunities MCP tools, archive/history shards, NAICS labels, Explorer API, JSON-RPC, HTTP edge, freshness, D1 read-replication & retry |
| `test/silent-error-audit.test.ts` | December 14, 2026 silent-error audit regressions (10 fixes across `tools.ts`, `entity-tools.ts`, `index.ts`, `name-matching.ts`, `attachments.ts`) |
| `test/attachments.test.ts` | R2 attachment bundle gunzip, text cleaning, page/offset slicing, MCP manifest/chunks, Explorer attachments API & edge/LRU cache |
| `test/entity-tools.test.ts` | `search_entities` filters, 50-byte D1 LIKE guard, SBA lapsed certs, quarantine notes, 1,000-record cap, unfinished refresh fail-closed |
| `test/exclusion-tools.test.ts` | `search_exclusions` UEI/CAGE/name/state filters, non-clearance caveats, index usage, unfinished refresh fail-closed |
| `test/name-matching.test.ts` | Canonical name normalization, suffix handling, DBA/individual matching, typo candidates |
| `test/name-index.test.ts` | `NAME_INDEX_DB` trigram index parity and generation-mismatch fallback |
| `test/answer-cache.test.ts` | Edge answer cache keys, load-stamp invalidation, 5-minute deadline rollover, hourly TTL |
| `test/explorer-fixes.test.ts` | December 2026 Explorer audit regressions (D2, D3, D4, D5, D7, D8, D9) |
| `test/claude-followup.test.ts` | SBA certification exit-date flags, exact-name ranking, zero-match non-clearance summaries, freshness boundaries |
| `test/alerts.test.ts` | Email alert subscribe/confirm/manage/unsubscribe flows, budgets, leases, SES/SNS handling |

## December 14, 2026 — Silent-Error Audit & Regression Round

### Scope
Full read-only code audit of `deploy/sam-gov/src/*` paired with read-only live JSON-RPC probes against `https://sam.1102tools.com/mcp` (`sam-gov 1.3.15`). All 10 confirmed silent-error findings were fixed with regression tests (175 → 185 tests; `npx tsc --noEmit` 0 errors; `tools-contract.json` exact match).

### Bugs fixed & regression tests
All 10 fixes are covered in `test/silent-error-audit.test.ts` (plus updated cache TTL assertion in `test/answer-cache.test.ts`):

1. **String-form array filters bypassing archive filtering (`src/tools.ts`):** `list()` accepted comma-separated strings (e.g., `naics_codes: "541511"`), but `unfilteredArch`, `unfilteredArchSum`, `facetFrom`, `sortedArchScanFrom`, and `useArchCoveringFacetWindow` checked `Array.isArray(args.*)`, causing 273x-inflated unfiltered archive rollup counts/totals on live probes. Fixed via `parsedList()`.
   - Test: `fix 1: string-form array filters with include_archived do not bypass archive filtering`
2. **`search_entities` 2–5 digit NAICS prefix returning 0 (`src/entity-tools.ts`):** Schema advertised 2–6 digits, but SQL ran exact `=`. Implemented prefix range matching (`>= c AND < upper`) on `primary_naics` and `any_naics` using existing indexes.
   - Test: `fix 2: search_entities supports 2-5 digit prefix range matching on primary_naics and any_naics`
3. **`get_opportunity` swallowing R2 attachment errors (`src/tools.ts`):** Passed `{throwOnError: true}` to `fetchAttachmentBundle`; R2 failures now throw `ToolError` on explicit attachment requests and emit a `"temporarily unavailable"` degraded note on manifest requests instead of masquerading as missing attachments.
   - Test: `fix 3: get_opportunity propagates R2 errors on attachment reads and emits degraded note on manifest`
4. **`search_opportunities` `ftsQuery` silent operator drop & symbol stripping (`src/tools.ts`):** Added `parseFtsQuery()` to emit explicit `notes` warnings when `OR`/`NOT`/`NEAR` are ignored (explaining AND semantics) or when symbol stripping reduces a multi-char token to 1 char (`C++` → `C`).
   - Test: `fix 4: search_opportunities warns when OR/NOT operators are dropped or symbols stripped to 1 char`
5. **`summarize_opportunities` unfiltered archive rollup undercount (`src/tools.ts`):** Verified `sum(rows.count) === parsed.total` before using `explorer_overview_rollup`, falling back to exact live `GROUP BY` whenever `agency`/`posted_month` is capped or has NULL `posted_date`.
   - Test: `fix 5: summarize_opportunities falls back to live GROUP BY when overview rollup is capped`
6. **24-hour edge answer cache freezing freshness & SBA `lapsed` (`src/index.ts`):** Reduced `CACHE_SECONDS` for `get_opportunity`, `search_entities`, and `search_exclusions` from `86400` to `3600` with hourly UTC bucketing (`@h<hour>`).
   - Tests: `fix 6: hourly UTC cache bucket rolls over get_opportunity across hour boundary`; updated `test/answer-cache.test.ts` (`max-age=3600`).
7. **`search_opportunities` SQL vs JS deadline sort mismatch (`src/tools.ts`):** Aligned JS `compareEntries` with SQL `orderFor` (`includePastDeadlines && !includeArchived`) when combining `include_archived`, `include_past_deadlines`, and `sort="deadline"`.
   - Test: `fix 7: search_opportunities SQL and JS deadline sort align with include_archived + include_past_deadlines`
8. **Silent D1 error swallowing in `get_data_status` & `get_opportunity` (`src/tools.ts`):** `getDataStatus` now propagates `historyDb`/`historyDbOlder` rejections; `getOpportunity` tracks secondary sibling/change query rejections in `degradedShards`.
   - Test: `fix 8: get_data_status propagates historyDb failure and get_opportunity flags degraded sibling queries`
9. **`possibleNameMatches` silent failure/truncation (`src/name-matching.ts`):** Emits `possibleMatchDegraded: true` + degraded note on `NAME_INDEX_DB` error/snapshot mismatch, and sets `possibleMatchCandidatesTruncated: true` when any trigram hits the 500-row FTS5 cap.
   - Test: `fix 9: possibleNameMatches emits degraded note on index error and flags 500-row trigram cap`
10. **Edge cases (`src/tools.ts`, `src/attachments.ts`, `src/explorer-api.ts`):** Escaped `%`/`_` wildcards in `agencyPredicate` (`agency: "%"` no longer matches all rows); rejected `attachment_offset`/`attachment_max_chars` without `attachment_index`/`attachment_filename`; added EOF note when `offset >= total_chars`; filtered `solicitation_number` `opportunity_changes` by resolved `notice_id` before `LIMIT 50`; aligned manifest `chars` with cleaned `total_chars`; imported missing `type RawAttachmentBundle` in `explorer-api.ts`.
    - Test: `fix 10: agency wildcard escaping, attachment offset/max_chars validation, sol change LIMIT, and manifest chars`

### Live probes that passed cleanly (pre-fix deployment `sam-gov 1.3.15`)
- `initialize` + `tools/list` exact JSON match with `tools-contract.json` (6 tools).
- Unknown tool and unknown parameter rejection (`isError: true` with allowed-key lists) across all 6 tools.
- `search_opportunities` input validation (malformed/impossible/inverted dates, invalid codes/limits/booleans, operator-only/punctuation-only keywords, >50-byte `agency` and `solicitation_number`).
- `get_opportunity` validation and valid attachment chunking (`ok_ocr`, slimmed response, accurate `next_offset`).
- `summarize_opportunities` validation and group-total reconciliation across all 7 `group_by` fields (current live shards have 93 agencies < 150 cap and < 80 months/shard).
- `search_entities` / `search_exclusions` validation, 1,000-record cap signaling, and opt-out/non-clearance caveats.
- `get_data_status` showing `logged_changes_count: 0` alongside `last_load.updated: 6` was verified **expected by design** (`scripts/load_sam_opportunities.py`: `row_hash` includes `is_latest` flips on normal amendments, while `build_change_statement()` only logs diffs in `DIFF_FIELDS`).

### Suggested next tests for future agents
Don't repeat the 10 MCP checks above once verified post-deploy; focus instead on:
1. **Post-deploy live smoke of the 10 fixes** on `https://sam.1102tools.com/mcp` (string-form `naics_codes` + `include_archived`, 4-digit `search_entities` NAICS, `ftsQuery` notes on `cloud NOT aws`/`C++`, `agency: "%"`, hourly cache rollover).
2. **Explorer HTTP API (`/api/explorer/*`):** Deep silent-error pass on `/api/explorer/search`, `/api/explorer/overview`, `/api/explorer/attachments/:id`, `/api/explorer/attachments-status`, and `.csv`/`.md` exports (including R2 503 and malformed query parameters).
3. **Rapid-burst concurrency on `search_entities` / `search_exclusions`:** Live audit observed occasional transient `"temporarily unavailable"` responses (~0.1s) on unspaced back-to-back calls vs clean ~2s-spaced calls; check D1/rate-limiter behavior under burst load.
4. **In-place edit tracking end-to-end:** Once a real SAM.gov in-place CSV edit occurs, verify `opportunity_changes` rows surface properly in `get_opportunity` revision history and `get_data_status`.
