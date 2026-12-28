# USAspending.gov MCP: Testing

2,481 Python regression tests (`2,066` passed, `415` skipped in offline mode: `379` live-gated plus `36` skipped when optional `_real_responses.json` is absent), plus `6` Cloudflare Worker tests in `deploy/usaspending/test/index.test.ts`.

## What is tested

All 55 tools, called through the MCP pipeline the way Claude or ChatGPT calls them (`mcp.call_tool`), not by calling the Python functions directly. That matters: testing through the pipeline surfaced more than 28 integration issues the earlier unit tests missed.

- **Input checks.** Dates (`YYYY-MM-DD`, reversed ranges), page and limit bounds, amount ranges, empty or whitespace-only code lists, control characters, misspelled parameter names, agency codes, recipient hashes, UEIs and award IDs. Bad input gets a specific message saying how to fix it, before any call to USAspending.
- **Filters that actually filter.** Searches with no real filter are refused instead of returning unfiltered data. Live tests flip one parameter at a time (sort order, agency, NAICS, set-aside, pricing, competition) and check that the answer changes.
- **Right answers, not just valid ones.** Monthly totals add up to the fiscal-year total, page 2 continues where page 1 stopped, and award type groups include the newer assistance codes.
- **Scope notes in answers.** Answers say when a date window matches awards rather than actions, when subcontract totals are cumulative, when federal-account program lists cover all years without dollars, when File C funding coverage is partial, and when recent DoD or USACE data may still be missing.
- **Recipients and vehicles.** Parent and child recipients stay separate, PIID lookups label exact, ambiguous and fuzzy matches, and IDV child orders are reachable in all three modes.
- **Shape and safety.** Unexpected or HTML error responses are never passed through as data, and IDs that would change the request path are rejected.
- **Hosted service.** Tool catalog, tool profiles, request guards, response cache timing, and shared request pacing.

Realistic contracting questions across all 55 tools (award histories, fiscal-year totals, subcontract reports, agency roles, vehicles and federal accounts) were also checked against the official API before release. Those results are in the [October 10, 2026 release record](../../docs/releases/2026-10-10-content-audit.md).

## How to run the tests

From `servers/usaspending-gov-mcp`:

```sh
PYTHONPATH=src uv run --python 3.12 python -m pytest -q                                          # default suite
USASPENDING_LIVE_TESTS=1 PYTHONPATH=src uv run --python 3.12 python -m pytest -q                 # add live tests (no API key needed)
USASPENDING_LIVE_TESTS=1 PYTHONPATH=src uv run --python 3.12 python -m pytest -q -m live_smoke   # small live set, about 10 calls
```

Live tests are paced 1-2 seconds apart automatically. A few tests in the default suite also read the public API. See [tests/README.md](tests/README.md) for what each test file covers.

## Known limits

- **Search history starts October 1, 2007.** USAspending rejects search dates before 2007-10-01.
- **Award date windows match awards, not actions.** A default date window matches awards active during it. For actual activity in a window, page through `spending_by_transaction` and deduplicate award identifiers.
- **Subcontract (FFATA) totals are cumulative.** `spending_by_subaward_grouped` totals are not trimmed to the requested period, and reported amounts can repeat cumulative values, so their sum is not net new subcontract spending.
- **Federal-account program lists are all-year.** They carry no dollar amounts and do not apply a fiscal year; use `get_federal_account_fy_snapshot` for single-year figures. Object-class totals are cumulative across all reported years.
- **Available fiscal years lag.** A year the source has not published yet (for example, right after October rollover) is rejected by the source; the answer explains the available years. Current-year data may be partial.
- **Reporting delays.** DoD and USACE procurement data has a 90-day reporting delay. Submission periods are a reporting calendar, not proof an agency submitted complete data.
- **No parent-vehicle filter by action date.** USAspending cannot filter IDV order obligations by fiscal action date and ordering agency. Vehicle values do not establish a legal ceiling or remaining capacity.
- **Empty IDV children can be a reporting gap.** `get_idv_children` can return zero orders for an active vehicle.
- **Recipient name matching is broad.** A parent-company search can return joint ventures whose names do not match the query; check names before presenting a definitive list.
- **Large responses.** A `limit=100` search can reach about 90K characters, and a DoD sub-agency request with `limit=3` returns about 113 KB because it includes every contracting-office child. Page in batches of 25-30 where possible.
- **Slow endpoints.** Agency overview endpoints can take 20+ seconds against the 30-second client timeout, and large aggregation questions can occasionally time out; asking again usually succeeds.
- **Rate limits.** USAspending does not publish numeric limits. The server paces its own requests and honors `Retry-After` without automatic retries.
- **Pending upstream change.** USAspending plans to replace the `subawards` flag with `spending_level`; the server does not expose `spending_level` yet.

## History

### 2026-12-21 Sweep, Fifth Round: Current-Year Assistance and Contract Numbers in Transaction Keywords

- **Silent error, current fiscal year assistance:** some hosted answers on grants and other assistance left out actions from the current fiscal year. Grants (including F001/F002) in October 2026: $62.4B, USAspending $258.5B. NASA grants with an action in FY2027 Q1: 503, USAspending 995; HHS 17,365 against 20,378. Assistance award searches, counts and sums that reach the current year now match USAspending.
- **Silent error, contract numbers in transaction keywords:** a transaction-search keyword matched longer contract numbers that only begin with it, which USAspending's transaction search does not do. "70B04C25F0000013" in FY2025-FY2027: 5 transactions, USAspending 0; "hhsn" in FY2027 Q1: 46, USAspending 8. Such keywords now follow USAspending's rule.
- **Tests:** 3 new tests (fail before, pass after); suite **384 passed**.

### 2026-12-21 Sweep, Fourth Round: PSC Families, Keyword Prefixes, Contract Numbers and Count Windows

- **Silent error, PSC families:** a PSC family ("D", "D3", "R4", "AC1") in `psc_codes` matched nothing in hosted answers; USAspending matches every code under it. DHS FY2025 with ["D3"]: 0 contracts and 0 IDVs, USAspending 531 and 84. Fixed; the figures now match USAspending's.
- **Silent error, multi-word keywords:** only the exact phrase and its plural matched; USAspending also matches words that begin with the last one. "software engineer" in FY2026: 15 contracts and 0 IDVs, now 238 and 100, as USAspending gives.
- **Silent error, count windows on assistance:** award counts ignored `date_type` for grants, loans and direct payments. DHS on 2026-12-01 by action date: 236 grants and 57 direct payments, now 15 and 8, as USAspending gives.
- **Silent error, contract numbers in keywords:** a keyword matched a contract number only whole; USAspending also matches its beginning. "70B04C25F0000013" counted 0 awards, now 4, so `lookup_piid` no longer answers "no match".
- **Tests:** 4 new tests and 2 extended (fail before, pass after); suite **335 passed**.

### 2026-12-21 Sweep, Third Round: Searches With No Window and Recipient Text

- **Silent error, no time window:** hosted searches with no time window counted FY2007, which USAspending's searches leave out (they start at 2007-10-01). VA NAICS 325412 with no window: 99,980 contracts, USAspending 76,680. Searches with no window now start where USAspending does.
- **Silent error, recipient text:** `recipient_search_text` on contracts matched only the beginning of a word in the award's latest recipient name; USAspending matches the text anywhere in the name, and the raw parent name too. "saic" in FY2025: 8 contracts and 5 IDVs, USAspending 52 and 15. NAICS 541512 for "booz allen" in FY2025: $2,739.19M, USAspending $2,749.24M. Those questions now give USAspending's figures exactly.
- **Tests:** 4 new tests (fail before, pass after) and 5 updated for the FY2007 rule; suite **332 passed**.

### 2026-12-21 Sweep, Second Round: More Old Awards

- **Silent error, awards signed before FY2007:** some old awards showed only part of their history. 223034416 (base 2003) showed Award Amount $11,108.67 and 2 transactions; USAspending has $131,839.81 and 3. Fixed.
- **Silent error, signing-date counts:** award counts with `date_type` `date_signed` or `new_awards_only` counted some old awards as newly signed. Coast Guard NAICS 334511 signed in FY2025: 256 contracts, USAspending 208. Fixed.
- **Silent error, old IDVs:** an IDV begun before FY2007 missed orders placed under it before then. ING05WRCN0500 listed 10 child awards, USAspending 15; GS05P04GAC0181 12 against 16. Its children, grandchildren, activity and amounts are now complete.
- **Tests:** 4 new tests and 1 extended (fail before, pass after); suite **328 passed**.

### 2026-12-21 Sweep: Old Awards and IDV Amounts

- **Silent error, awards begun before FY2007:** part of an old award's history was read as the whole. DTFT6004D00013 (begun 2004, $21.7M on USAspending) came back $0.00 with a 2008 start date; NAS902007 listed 9 of its 49 transactions; award counts missed old awards still active in the window (DHS NAICS 541512 FY2024 IDVs: 45, USAspending 46). Fixed in award search, counts, transactions, award detail and IDV children, activity and amounts.
- **Silent error, IDV amounts:** File C account obligations and outlays for an IDV's orders came back null where USAspending has them (47QSWA18D008Q: $258.9M obligations, $182.6M outlays). Fixed.
- **Tests:** 3 new tests (fail before, pass after); suite **324 passed**.

### 2026-12-19 Night: Plain-Words Errors (#447)

- **Raw errors P1:** users saw "HTTP 404 ... API response: ...", pydantic validation dumps, "HTTP 403: Access Denied" and internal exception text. Errors now say what happened and what to do: a wrong argument names the setting and what the tool accepts; a missing award points to search_awards or lookup_piid; any other refusal says it is on the government's side; unexpected failures never show their text; unknown tools read plainly (released 1.0.46).
- **Tests:** 15 new (`test_plain_errors.py`); offline Python **2,153 passed, 415 skipped, 0 failed**; Worker 12 passed; shared edge **70 passed**.

### 2026-12-19 Evening: Classroom Line, Own-Call Labeling, "Access Denied" Errors (#430, #443, #444)

- **Classroom bursts:** many users from one network were refused; they now wait in line instead (#430, released 1.0.43).
- **Usage counts:** my own test calls are labeled by a secret header and kept out of usage counts (#443, released 1.0.44). Verified: a labeled call was recorded as my own.
- **"Access Denied":** for about 18 minutes some tools returned "HTTP 403: Access Denied" to users; fixed (#444, released 1.0.45). Tests: 67 shared edge tests pass.

### 2026-12-19 Overnight Audit Rounds 1–4 (`1.0.42`)

- **Fixes:** award totals from transaction sums, keyword matching on the award's own fields, recipient autocomplete in any word order (#415); NAICS category names (#417).

### 2026-12-16 9-MCP Polish Pass & PyPI Release (`1.0.32` / `24cfef5`)

- **Worker edge polish (`deploy/usaspending/src/index.ts`):** Enabled `GET || HEAD` on `publicDocs` (with `Cache-Control: no-store` on `/.well-known/openai-apps-challenge`), added `Allow: GET` on `/health` 405, moved `withinLocalLimit()` after method/body-size checks with `body`, added `sanitizeForwardHeaders(headers, env)`, and wrapped `catch` `explainUnavailable()` with `logToolCall()`.
- **Python date-trimming polish (`servers/usaspending-gov-mcp/src/usaspending_gov_mcp/server.py`):** Added `.strip()` to `_validate_date()` and `_dod_lag_note()` so padded ISO dates (`" 2026-12-01 "`) parse cleanly; added 2 offline regression tests in `tests/test_validation.py`.
- **Verification & Release:** Offline Python **2,066 passed, 415 skipped, 0 failed**; Worker **6 passed, 0 failed** (`tsc --noEmit` green); deployed `usaspending-mcp` to Cloudflare, published `usaspending-gov-mcp` `1.0.32` to PyPI, and verified live (`HEAD /privacy` 200, `POST /health` 405 `Allow: GET`, padded dates `isError: false`).

### 2026-12-15 8-MCP Read-Only P0/P1 Sweep (`1.0.31`)

- Audited `deploy/usaspending/src/` (`RollingBudget` DO, edge cache TTLs, header scrubbing) and probed live endpoints (`awards_last_updated`, `list_toptier_agencies`, `get_agency_overview`, `get_agency_awards`, `get_state_profile`, `get_naics_details`, `lookup_piid`, `search_recipients`, `get_glossary`, `search_awards` with string coercion and reversed dates, `get_award_detail`, and error-cache bypass).
- **Result:** **0 P0 / 0 P1 confirmed** (`check_hosted_health.py usaspending` ok).

### 2026-12-14 Round 2 P0–P2 Audit Maintenance (`1.0.31`)

- Applied USA-2 through USA-8 fixes across `server.py`, `http.py`, `deploy/usaspending/src/index.ts`, and `deploy/usaspending/src/rolling-budget.ts`, updated `deploy/usaspending/tools-contract.json` (3 description updates, 55/55 tools verified), and synced `_pacing.py` and `_admission.py`.
- **Verification:** Added 46 regression tests (now consolidated in `tests/test_audit_regressions.py`) and expanded `deploy/usaspending/test/index.test.ts`. Offline Python **2,064 passed, 415 skipped, 0 failed**; Worker **6 passed, 0 failed**.

### 2026-12-14 Silent-Error Audit & Fixes

- **Edge L1 TTL & release verification (`deploy/usaspending/src/cache-ttl.ts`, `src/index.ts`, `src/public-docs.ts`, `http.py`):** Added `get_agency_overview` and `get_agency_awards` to `USASPENDING_CACHE_TTL`, shortened Edge L1 TTLs to 15 minutes (`900s`, with `awards_last_updated` at `300s`) to align with Python's `_data_version()` retirement window, updated `/privacy` TTL disclosures, and emitted `X-1102tools-Release: <RELEASE_SHA>` on `/mcp` responses when `RELEASE_SHA` is set.
- **IDV & award ID validation (`server.py`):** Made `get_idv_children` call `_resolve_idv_award_id` unconditionally and normalize lowercase `cont_idv_` prefixes; validated `generated_award_id`/`award_id` (generated ID or numeric internal ID) in `get_transactions`, `get_award_funding`, and `search_subawards` with guidance pointing bare PIIDs to `lookup_piid()` / `search_awards()`.
- **Filter & query guards (`server.py`):** Added no-filter guard, `< 0` amount checks, `_UEI_RE`/non-empty `recipient_uei` validation, control-character checks, and `sort`-in-`fields` syncing to `spending_by_transaction`; stripped `keywords` before length checks, rejected whitespace-only agency/recipient filters, uppercased `award_ids`, and centralized control-character checks in `_build_filters`; added no-filter guard and `_coerce_code_list` normalization for `award_type_codes` in `spending_by_subaward_grouped`.
- **Federal accounts, recipient years, and response resilience (`server.py`):** Rejected negative `account_id` and attached `data_note` on empty explicit-FY `get_federal_account_fy_snapshot` and empty `object_classes`/`program_activities`; bounded `_normalize_year` to `2008..current_fy` (plus `"all"`/`"latest"`) in `get_recipient_profile` and `get_recipient_children`; guarded missing/null response keys in `new_awards_over_time(group="fiscal_year")` and `get_federal_account_program_activities` (preserving accumulated pages); requested 500 rows in `autocomplete_naics(exclude_retired=True)` and disclosed upstream-cap truncation in `_note`.
- **Visible 4xx guidance (`server.py`, `_sdk_error_assertions.py`):** Raised `UpstreamValidationError(RuntimeError, ToolError)` from `_cached` on HTTP 4xx so `_format_http_error` repair guidance survives `mcp>=2.3` without masking.
- **Test hygiene & new coverage:** Replaced the no-op `test_awards_last_updated_no_args` with a real mocked call, marked `test_q20_real_fixture_passes` `skipif` when `_real_responses.json` is absent, added 70 offline regression tests (now in `tests/test_audit_regressions.py`), 2 HTTP release-header tests (now in `tests/test_hosted.py`), and 3 Worker tests (`deploy/usaspending/test/index.test.ts`). Verified `2,018 passed, 415 skipped` offline Python (`0` failures), `3/3` Worker tests, and `55/55` hosted tool contract parity.

Earlier audit rounds and fixes are in this file's git history and in [changelog.md](changelog.md). The Round 11 paced live campaign anchors (now in `tests/test_audit_regressions.py`) are in this file's git history.
