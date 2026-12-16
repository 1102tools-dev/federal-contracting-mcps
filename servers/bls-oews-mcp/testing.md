# BLS OEWS MCP: Testing

328 regression tests: 327 run offline on every release, and 1 optional parity check compares the bundled data with the live BLS API when you turn it on.

## What is tested

All 8 tools, called through the MCP pipeline the way Claude or ChatGPT calls them (`mcp.call_tool`), not by calling the Python functions directly.

- **Right wages, not just valid answers.** Tests assert exact values from the bundled May 2025 release for national, state, metro and industry estimates. A cross-foot check (each hourly percentile x 2080 must equal its annual counterpart) guards against the percentile-label shift that once returned the 75th percentile as the hourly median.
- **Bundled data integrity.** Manifest and database hashes, source provenance, golden values, BLS footnotes, and the `source` block on every tool answer. The database builder is tested on synthetic BLS files for repeatable output and for failing loudly on schema drift.
- **Missing and limited wages.** Annual-only occupations (such as postsecondary teachers) and hourly-only occupations (such as musicians and performers) keep the published measure, explain the gap with the BLS footnote, and point to the alternate measure. Top-coded wages keep BLS's published lower bound. Unreleased cells keep employment and footnotes.
- **IGCE benchmarks.** Burden multiplier arithmetic, the release month and escalation note, published hourly values where BLS has them, and warnings for high relative standard errors.
- **Input checks.** SOC codes, area codes, state FIPS padding, unsupported years, and national requests for ratios that BLS publishes only for states and metros. Bad input gets a specific message saying how to fix it.
- **Hosted service.** Tool catalog, host/origin/size guards, `/health`, and the hosted startup check.

Realistic contracting wage questions (IT, engineering, trades, social services, education, transportation and more) were also checked against BLS source values before release. Those results are in the [October 10, 2026 release record](../../docs/releases/2026-10-10-content-audit.md).

## How to run the tests

From `servers/bls-oews-mcp`:

```sh
uv run pytest                                              # offline suite (network blocked)
BLS_LIVE_TESTS=1 uv run pytest tests/test_live_parity.py   # live BLS API parity check (no key, one request)
```

`conftest.py` blocks all network access except the one parity check, and unpacks the bundled database into a temporary `BLS_OEWS_DATA_DIR` for the test session. See [tests/README.md](tests/README.md) for what each test file covers.

## Known limits

- **One release is bundled.** Answers come from the May 2025 estimates. Other years return an error pointing to the historical tables at [bls.gov/oes/tables.htm](https://www.bls.gov/oes/tables.htm).
- **The next BLS release.** A new release (expected spring 2027) is detected by the weekly source watch and ships as a reviewed package release; the rebuild, golden values and parity check are repeated then.
- **Parity beyond the sample.** The live comparison covers a fixed 25-series sample; the rest of the release relies on the builder's one-to-one copy of BLS's published values.
- **Some wages are not published.** BLS publishes only annual wages for some occupations and only hourly wages for others. The server shows the published measure and the BLS footnote; it does not invent the missing one.
- **Ratios by scope.** Employment per 1,000 jobs and location quotient are available for states and metros, not nationally.
- **Base wages, not prices.** OEWS wages exclude fringe, overhead, G&A and profit. Burden multipliers are the caller's assumptions, and May 2025 wages need escalation to the period of performance.
- **BLS footnote file.** Direct download of BLS's flat footnote file returned HTTP 403 during October 2026 checks; footnotes were confirmed through the BLS API instead.

## History

### 2026-12-16 9-MCP Polish Pass & PyPI Release (`1.1.9`)

- Updated hosted Worker `deploy/bls-oews/src/worker.ts` for cross-server edge parity: allow `HEAD` on `publicDocs` (null body), set `Allow: GET` on `/health` HTTP 405, move `withinLocalLimit` after method/body/listen checks with `body`, and lowercase `Content-Type` before legacy media-type validation (so `Application/JSON` returns 200 instead of 415).
- Normalized `occ_code` returned by `igce_wage_benchmark` in both `deploy/bls-oews/src/tools.ts` and `servers/bls-oews-mcp/src/bls_oews_mcp/server.py` (e.g. `" 15-1252 "` → `"151252"`, matching `get_wage_data` and `compare_metros` with full Python/TS parity).
- **Verification:** Added Worker regression tests in `deploy/bls-oews/test/tools.test.ts` and Python regression test `test_igce_benchmark_normalizes_occ_code` in `tests/test_validation.py`. Offline Python **327 passed, 1 skipped, 0 failed**; Worker `deploy/bls-oews` `npm run check && npm test` (**38 passed, 0 failed**); deployed `bls-oews-mcp` (`657fcc1b-fa5e-4be2-9630-fe3d72fcf875`), published `bls-oews-mcp` **`1.1.9`** to PyPI, and verified live (`HEAD /privacy` 200, `POST /health` 405 `Allow: GET`, `Content-Type: Application/JSON` 200, `igce_wage_benchmark` normalized `occ_code: "151252"`).

### 2026-12-15 8-MCP Read-Only P0/P1 Sweep (`1.1.8`)

- Audited `deploy/bls-oews/src/` and `scripts/load_bls_oews.py` (version-keyed edge cache, `WITHOUT ROWID` bound queries, atomic release switch) and probed all 8 hosted tools across 16 live MCP calls (national/state/metro wages, string multipliers, annual-only occupations, and `2026-07-28` envelope validation).
- **Result:** **0 P0 / 0 P1 confirmed** (`check_hosted_health.py bls-oews` ok).

### 2026-12-14 Round 2 P0–P2 Audit Maintenance (`1.1.8`)

- Hardened `server.py` snapshot handling, `deploy/bls-oews/src/worker.ts`, and synced `_pacing.py`.
- **Verification:** Offline Python **326 passed, 1 skipped, 0 failed**; Worker `deploy/bls-oews` **37 passed, 0 failed**; `check_hosted_contract.py bls-oews` (8/8 unchanged).

### 2026-12-14 Silent-Error Audit & Fixes

Hardened input validation, comparison error reporting, local snapshot readiness, and the hosted Worker edge cache (v1.1.7) while keeping all 8 tool definitions in `tools-contract.json` unchanged:

- **Hosted Worker (`deploy/bls-oews/`):** Passed protocol-era `variant` (`"2026-07-28"` vs. `"handshake"`) and `request` to `withEdgeCache` after request, header, JSON-RPC, and exact rate-limit checks; preserved `.0` float formatting (`structuredContent`), `dumpsPython` escaping, and large integer IDs on cache hits; switched `/privacy` to release-neutral wording.
- **Shared tool logic (`server.py` & `tools.ts`):** Cleared ignored `area_code` and preserved the ignored-area `_note` in `igce_wage_benchmark` at national scope; rejected `NaN`/`inf` burden multipliers; rejected booleans before numeric coercion across all tools; tightened SOC dash validation (`^\d{6}$|^\d{2}-\d{4}$`) and non-finite cell parsing; rejected blank `occ_codes` and emitted `_note` on ignored national `area_code` in `compare_occupations`; checked occupation and area existence in `compare_metros` and `compare_occupations` so `no_data_reason` names the actual cause, `data_year` is `null` when no series match, and nonexistent codes are not flagged `suppressed: true`.
- **Local Python & build pipeline:** Percent-encoded SQLite URIs via `Path.resolve().as_uri()`, added `snapshot.verify()` readiness checks to `/health` (HTTP 503 on failure), aligned `build_oews_db.py` manifest counts and cache validators (`ETag`/`Last-Modified`), and updated `check_sources.py` timestamp comparison and refresh instructions.
- **Verification:** Fixed 11 vacuous `try/except` tests in `tests/test_wages_and_benchmarks.py` (formerly `test_audit_r6.py`) and added regression suites in `tests/test_validation.py` (formerly `test_audit_fixes.py`), `deploy/bls-oews/test/tools.test.ts`, and `deploy/bls-oews/test/parity-cases.json`. Results: `pytest` **326 passed, 1 skipped** (live parity), Worker `npm run check && npm test` **35 passed, 0 failed**, `parity.py` **236 cases (222 identical, 14 documented differences, 0 unexpected differences)**, `check_hosted_contract.py bls-oews`, `sync_pacing.py --check`, and `validate_versions.py` all green.

Earlier audit rounds, fixes and release checks are in this file's git history and in [changelog.md](changelog.md).
