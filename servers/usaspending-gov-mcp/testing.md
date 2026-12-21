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

### 2026-12-21 Copy Alarms: New Mismatches, Ref Jobs, Deploy Blips and Cached Answers

Fixes asked for by the owner (the origin server's alarm `deploy/origin/copy-health.py`, its updater and the hosted health check; no tool answer changes).

- **Ref units unwatched P2:** the alarm matched only `*copy*`, `*sync*`, `sam-history*` and `mcp-origin-update*`, so a failed `usaspending-ref-cfda` (failed 2026-12-20 16:16 UTC) never alerted. It now watches every `usaspending-*` unit (ref snapshots, compare, subawards, File C).
- **A new mismatch looked like the old one P2:** `usaspending-copy-compare` stayed failed on known mismatches, and a new one produced the same "unit failed [exit-code status=1]" subject. The compare's result file (`compare-last.json`, written by the compare once the companion PR is merged) makes each mismatch its own problem, named in brackets; a new one alerts at once with "NEW:" and the question in the subject while the known ones only get the 12-hour reminder. A problem that comes and goes (the copy-call timeouts on 2026-12-21) no longer alerts each time it comes back within 12 hours.
- **Updater restarting the copy mid-job P3:** the updater waited only for `usaspending-copy-sync`; it now leaves the copy's image, container and host scripts alone while any `usaspending-copy-*` or `usaspending-ref-*` job runs.
- **Deploy blips P3:** a container being recreated by a deploy made the alarm mail "/health unreadable" (2026-12-20 01:22 and 22:36). Once is now a warning; still unreadable at the next check (15 minutes on) is a problem.
- **Cached answer passed P3:** the hosted health check's copy question repeated within a run (the retries ask in the same 30-minute slot), and an answer-cache hit was marked ok ("copy not exercised this run"). A cache hit now leads to another question this run has not asked, and every one cached fails the check.
- **Compare errors and restarts P3 (companion PR):** `compare_live.py` exited 0 when checks errored (2026-12-20: 11 copy errors during a deploy restart). It now asks the errored questions again once the copy is healthy, notices a restart by the container's start time, exits 3 when checks still could not run, and writes `compare-last.json`. Merged separately, after the nightly sync, because a change to the copy's folder restarts the copy.
- **Tests:** `tests/test_origin_copy_health.py` (6 new), `tests/test_origin_update_sh.py` (1 new) and `tests/test_release_guards.py` (1 new), all failing before the fix; 23, 22 (+1 skipped) and 91 passed. A dry run of the new alarm on the origin server reported only the open compare failure.

### 2026-12-21 Copy Image Missing a Module

- **P0, copy down:** after #497 the copy's image did not include `award_detail.py`, so the copy crashed on start (ModuleNotFoundError) and every copy tool fell back to live. The module is now copied into the image, and `tests/test_dockerfile_modules.py` checks that every local module `server.py` imports is in the image; it fails before the fix.

### 2026-12-21 Sweep, Fifth Round: Assistance for the Current Fiscal Year and Contract Numbers in Transaction Keywords

Check-only round: a wrong answer is sent to live with a named reason; the copy's matching is not changed.

- **Silent error, current fiscal year missing from the assistance copy:** the assistance copy held the full files for FY2008-FY2026, with data dated 2026-12-14 (FY2027), and counted itself complete on the rule that a year with no full file holds only actions changed after the data date. FY2027 began on 2026-10-01, so its actions changed between then and the start of the monthly Delta file and daily checks were in no file the copy read. Grants (including F001/F002) in October 2026: copy $62.4B, live $258.5B. NASA grants with an action in FY2027 Q1: copy 503, live 995; HHS 17,365, live 20,378. Johns Hopkins grants by action date in FY2026: copy 2,368, live 2,345 (R01HL138728's action of 2026-10-08, its latest, is not in the copy). Until the copy holds the full file of its data date's fiscal year (`assistance_current_fy_not_loaded`): assistance award searches and counts go to live, and so do assistance sums (spending over time, categories) whose window reaches that year. A count or sum that covers contracts too goes to live whole rather than as a contracts-only answer; a contracts-only filter (NAICS, PSC, set-aside) still counts on the copy.
- **Silent error, contract numbers in transaction keywords:** the fourth round made keywords match the start of a contract number, as live's award search does. The transaction search shares that match, but live's transaction search (`keyword_search`) matches a contract number only whole. "70B04C25F0000013" in FY2025-FY2027: copy 5 transactions (70B04C25F00000133 to 139), live 0; "hhsn" in FY2027 Q1: copy 46 transactions, live 8 (HHSN272201700082C and other HHSN contracts matched on their number only). A transaction-search keyword that begins a longer contract number now goes to live (`tx_keyword_piid_prefix`); ordinary words begin none.
- **Checked, not a copy error:** "hhsn" in FY2026 award search: copy 384 contracts, live 317. Every one of the 67 more holds an HHSN contract number in its description; most likely live expands a short prefix to a limited number of index terms and so misses some (not proven).
- **Tests:** 3 new copy tests (fail before, pass after); copy suite **384 passed**.

### 2026-12-21 Sweep, Fourth Round: PSC Families, Keyword Prefixes, Contract Numbers, Count Windows and the Sync Start on the Copy

- **Silent error, PSC families:** the copy matched each `psc_codes` value as a whole four-character code. Live reads it as a node of the PSC tree, so a family ("D", "D3", "R4", "AC1") matches every code under it. DHS FY2025 with ["D3"]: copy 0 contracts and 0 IDVs, live 531 and 84; spending by PSC category with ["R4"] listed nothing, live R425, R408, R499... The copy now matches the code as a prefix (as it does NAICS), which gives live's figures on the full copy; lower case and other shapes go to live.
- **Silent error, multi-word keywords:** award search and counts matched a multi-word keyword as the exact phrase plus the plural of its last word (a speed shortcut). Live matches the last word as a prefix: "software engineer" in FY2026, copy 15 contracts and 0 IDVs, live 238 and 100 (descriptions with "software engineering"). The copy now uses live's phrase prefix and gives 238 and 100.
- **Silent error, count windows on assistance:** award counts read the grant, loan, direct payment and other part by the default window rule whatever the `date_type`. DHS on 2026-12-01 by action date: copy 236 grants and 57 direct payments, live 15 and 8; by last modified date 2026-12-01 to 12-10, 239 grants against live's 110. Counts now read the window with its date type (action date gives live's 15 and 8); a date type the assistance copy cannot read is answered for contracts and IDVs only, said in the answer's messages.
- **Silent error, sync start after a rebuild:** after the copy was rebuilt from full files, the first nightly run took the files' names (written 2026-12-15 to 12-18) as the day their data was complete and fetched changes from 2026-12-10. The files held changes only through 2026-12-03, so every FY2007-FY2023 transaction changed or first loaded on 2026-12-04 to 12-09 was missing or stale (about 1,000 a working day; DHS awards last modified on 2026-12-09: copy 292, live 337; FPDS confirms the newer records). Base builds now record each source file's newest modification date and the sync starts from the oldest of them; a base without it counts a full file 21 days older than its name. The days already missed need one catch-up export.
- **Silent error, contract numbers in keywords:** live matches every keyword as a prefix of the award's contract number, ignoring case; the copy matched only a whole contract number of six or more characters with a digit. "70B04C25F0000013" counted 0 awards, live 4 (70B04C25F00000133 to 139), so `lookup_piid`'s fallback search answered "no match"; "hhsn" in FY2025-FY2026 counted 166 contracts and 1 IDV, live 317 and 242 (every HHSN contract number). The copy now matches the prefix, from a PIID-sorted table in the hot file (a hot file built before it sends such keyword searches to live); on the full copy "70B04C25F0000013" gives live's 4.
- **Checked, not a copy error:** "booz allen" with no window, copy 3 more IDVs and 2 more contracts than live: the three IDVs (W15QKN14D0063, W15QKN17D0031, W52P1J17G0006) are in FPDS and the copy but not in live at all; 2T02 under W91QUZ06D0019 has ten actions in FPDS and the copy, base only in live.
- **Tests:** 4 new copy tests and 2 extended (fail before, pass after); copy suite **335 passed**.

### 2026-12-21 Sweep, Third Round: Searches With No Window and Recipient Text on the Copy

- **Silent error, no time window:** a search with no time window counted and summed FY2007, which live's search indexes do not hold (they start at 2007-10-01). VA NAICS 325412 with no window: copy 99,980 contracts and 3,900 IDVs, live 76,680 and 3,846 (exactly the copy's awards last active on or after 2007-10-01); V765PPVFY07APRTOAUG (VA, $269M, all in 2007) was found by contract number in the copy, not in live; spending by recipient for the same filters gave Cardinal Health $306.74M, live $304.23M (its FY2007 transactions). Award search, counts (the contract-number count too), transaction search and categories with no window now start where live does.
- **Silent error, recipient text:** the copy matched `recipient_search_text` on contracts as a word prefix of the award's latest recipient name, through its keyword index. Live matches the text anywhere in the name, and on awards also the raw parent name (on transactions each transaction's own recipient and parent names). "saic" in FY2025: copy 8 contracts and 5 IDVs, live 52 and 15 (MOSAIC ATM and others). "SCIENCE APPLICATIONS INTERNATIONAL" in FY2026: live 128,676 contracts (127,530 are ASRC Federal Facilities Logistics orders whose raw parent name is SAIC's); the copy found about 1,300. "booz allen" with no window: live 13 more IDVs, exactly those whose raw parent name is Booz Allen's. NAICS 541512 for "booz allen" in FY2025: copy $2,739.19M, live $2,749.24M. The copy now applies live's rule (the one the assistance copy already used); on the full copy those questions give live's figures exactly. Quoted text, and a short id-like term that reaches a recipient only through an id, go to live.
- **Tests:** 4 new copy tests (fail before, pass after) and 5 updated for the FY2007 rule; copy suite **332 passed**.

### 2026-12-21 Sweep, Second Round: More Old-Award Gaps on the Copy

- **Silent error, base row before FY2007:** 17 awards have their base row in the copy dated before the contract files start (FY2007) but none of the actions between it and FY2007. 223034416 (base 2003, closed out 2026-12-14) showed Award Amount $11,108.67 and 2 transactions; live $131,839.81 and 3 (modification 4 of 2005 is not in the copy). Such an award now counts as begun before the copy: searches it could be in, its transactions and its parent IDV's answers go to live.
- **Silent error, signing-date counts:** award counts with `date_type` `date_signed` or `new_awards_only` counted awards begun before the copy by their first action in the copy. Coast Guard NAICS 334511 signed in FY2025: copy 256 contracts, live 208 (the 48 more were old awards whose first action in the copy is in FY2025). Award searches with such a window could leave out an old award whose first action in the copy is after the window but whose real signing is in it. Such counts and searches now go to live when one of those awards could be in the window.
- **Silent error, old IDVs:** an IDV begun before FY2007 missed the orders placed under it before then that never had a later action. ING05WRCN0500 listed 10 child awards, live 15 (W0001-W0005, 2005-2006); GS05P04GAC0181 12, live 16. Its children, grandchildren, activity and amounts now go to live, and so do an IDV's grandchildren, activity and amounts when one of its child IDVs began before FY2007.
- **Tests:** 4 new copy tests and 1 extended (fail before, pass after); copy suite **328 passed**.

### 2026-12-21 Sweep: Old Awards and IDV Amounts on the Copy

- **Silent error, awards begun before FY2007:** the copy's contract files start at FY2007, so an award begun earlier holds only part of its history there. Answers read that part as the whole: DTFT6004D00013 (begun 2004, live $21.7M) came back $0.00 with a 2008 start date; NAS902007's transactions listed 9 of 49; award counts missed old awards whose latest action reaches the window (DHS NAICS 541512 FY2024 IDVs: copy 45, live 46, the missing one begun 2003). The copy now sends to live any award search such an award could appear in, any count it would change, and its transactions, award detail and parent IDV's children, activity and amounts.
- **Silent error, IDV amounts:** the copy returned null for the children's File C account obligations and outlays where live has them (47QSWA18D008Q: $258.9M obligations, $182.6M outlays). IDV amounts now go to live until the copy can fill them.
- **Tests:** 3 new copy tests (fail before, pass after); copy suite **324 passed**.

### 2026-12-20 Outage Pace and Government Pushback

- **Outage P1:** with the 1102tools server down, every hosted call went straight to USAspending under the same per-person limits as normal, so a classroom could send hundreds a minute and get the shared addresses blocked. During an outage, calls that go to USAspending are now paced for all users together: 30 a minute, 5 at once, a short wait in line before a plain refusal ("Too many people are asking at once; try again in about a minute"). Edge-cache hits and answers from the 1102tools server do not count, and normal operation is unchanged.
- **Government pushback P1:** a 403 block from USAspending during an outage was not treated as a reason to slow down. A 429 or a 403 block now pauses outage calls (Retry-After, or 2 minutes after a 403) with a plain message instead of asking again.
- **Capacity dashboard:** outage refusals are recorded as their own limit, `failover`.
- **Tests:** 9 new shared edge tests; shared edge **79 passed**; Worker **12 passed**.

### 2026-12-20 Overnight: Full Day Audit, Missing Actions, Three More Tools on the Copy (#452, #453)

- **Full day audit (one time):** every day from 2007-10-01 to 2026-06-30 (6,848 days) checked against live for contracts and IDVs. No missing days. Where copy and live differ, FPDS settled it: on six of seven days checked the copy matched FPDS and live was off.
- **Missing actions P1:** the copy lacked a $89.9M Navy modification from 2020-11-02 that FPDS and live both have. All 30 days where the copy was short are queued to be fetched again by the nightly sync.
- **Grants copy freshness P1:** the grants copy could only update monthly and called itself incomplete because FY2027 has no grants yet. It now checks for changed grants daily and counts as complete once the daily checks are continuous (#452). It stays off until proven against live.
- **Agency snapshot failure P2:** one agency's 4 MB office answer was cut off on every try and failed the whole run; that step now skips and notes the gap (#453).
- **Copy compare:** agency lookup 7 of 8 matched, 1 handed to live by design; PSC exact codes 5 of 5 matched, description searches handed to live; agency list matched. All three now answer from the copy (released 1.0.47). NAICS lookup stays live: live returns rows in no fixed order.
- **Tests:** copy suite **145 passed**.

### 2026-12-19 Night: Plain-Words Errors (#447)

- **Raw errors P1:** users saw "HTTP 404 ... API response: ...", pydantic validation dumps, "HTTP 403: Access Denied" and internal exception text. Errors now say what happened and what to do: a wrong argument names the setting and what the tool accepts; a missing award points to search_awards or lookup_piid; any other refusal says it is on the government's side; unexpected failures never show their text; unknown tools read plainly (released 1.0.46).
- **Fallback kept:** the government's status now reaches the Worker in a header instead of the text, so a 403 on the origin server's address still falls back and a 404 or 400 never does.
- **Tests:** 15 new (`test_plain_errors.py`); offline Python **2,153 passed, 415 skipped, 0 failed**; Worker 12 passed; shared edge **70 passed**.

### 2026-12-19 Evening: Classroom Line, Copy Tool List, Own-Call Labeling, Government Block Fallback (#429, #430, #433, #441, #443, #444)

- **Agency snapshot:** one agency page that always failed stopped the whole reference snapshot; it is now skipped and reported (#429).
- **Classroom bursts:** many users from one network were refused; they now wait in line instead (#430, released 1.0.43).
- **Compare alarm:** days where the copy holds more than live (deletions live has applied but the copy has not yet) are a note, not a daily alarm (#433).
- **Copy tool list:** the hosted list of tools answered from the copy named tools that actually went to live; the list now matches what runs (9 tools) (#441).
- **Usage counts:** our own test calls are labeled by a secret header and kept out of usage counts (#443, released 1.0.44). Verified: a labeled call was recorded as our own.
- **Government block:** USAspending blocked the origin server's address for about 18 minutes and live-path tools returned "HTTP 403: Access Denied" to users. Those answers now fall back to Cloudflare automatically (#444, released 1.0.45). Tests: 67 shared edge tests pass.

### 2026-12-19 Daytime Audit: Sync Fixes and Missing-Day Re-fetch (#421–#424, #426, #427)

- **Sync fixes:** the nightly apply failed partway and the data date stayed at 12-18; apply now commits step by step (#421) and drops the key-table indexes instead of rebuilding them, since lookups are answered from the hot file and a base only goes live once its hot file is built and checked (#422).
- **Data date capped on a reused export:** a sync re-run got back an export USAspending had made earlier and claimed changes through 12-19. The data date is now capped at the day before any export file made before the run read USAspending's last-updated date (#423).
- **IDV queries back on the copy:** `get_idv_amounts` and `get_idv_activity` were timing out and passing to live; the copy now answers them from precomputed per-award tables in the hot file (#423).
- **Missing days found vs live:** Nov 10–11 (live had ~$150M of civilian transactions republished after 12-18 with old last-modified dates, which the changed-records export never offered again), Nov 6 and Oct 14; and Aug 11–Sep 4 DoD actions (~$3.4B) that were never fetched because they fell between the yearly files and the nightly DoD window.
- **Fix:** `compare_live.py` writes days off from live to `refetch_days.json` and the next sync re-fetches them whole by action date, replacing rows by transaction key and clearing the days once the new base is live; a failed re-fetch keeps them (#424). The day-total check now looks 150 days back (was 60) and queues any day off by more than 1.5%; a mismatch is still only above 5% (#426). The nightly compare ran with a read-only data folder and could not write that queue; fixed (#427).
- **Re-fetches:** the Nov and Oct days were re-fetched and applied 12-19, then Aug 3–Sep 4 (683,956 rows).
- **Verification:** compare_live after all re-fetches: **170 compared, 169 matched, 1 mismatched** (Oct 14, where the copy still holds transactions live deleted). Monthly contract totals for Oct 2007–Dec 2026 against live: no month where the copy has less; 21 months in 2015–2021 hold 0.5–1.1% more (deletions not yet applied; open). FPDS spot check: 63 of 63 sampled transactions (25 small FY2025 orders, 38 large actions across 2008–2026) match FPDS's obligated amount to the cent. 93 copy tests pass.
- **Open:** apply USAspending's deletions for 2015–2021 and Oct 14; day-by-day totals for 2007–2026 against live.

### 2026-12-19 Overnight Audit Rounds 1–4: Copy Correctness and Completeness (`1.0.42`)

- **Every difference traced to live's own records:** the 90 awards live counted for NAICS 541512 in Q3 FY26 and the copy did not were deleted on live (4) or had no action in the window per live's transactions (86); the one extra award has a 2026-07-01 action in live's record. The $9,100.22 DOC difference and the six largest day differences were transactions in live's award records that live's search index lacks. The copy was right in every case.
- **No missing days:** daily contract totals for 2026-08-19..12-16 (120 days) compared with live: 86 days exact, the rest within 1.2% (live's index lag).
- **Fixes:** award totals from transaction sums, keyword index on the award's own fields, recipient autocomplete in any word order (#415); NAICS category names from `ref/naics.json` (#417); copy memory budget DuckDB 3GB and 128MB index cache per worker after the copy sat at 4.6GB of its 6g limit (#419).
- **Alarm:** `compare_live.py` notes live's index drift (counts 1%, totals 0.05%) and fails on any of the last 60 days more than 5% apart. origin-host run: **80 queries, 80 matched**.
- **Stay on live:** `get_award_detail` (agency ids, account obligations, business categories, NAICS/PSC parents, subaward counts differ field by field), `search_awards`, the autocompletes and `search_recipients`.

### 2026-12-16 9-MCP Polish Pass & PyPI Release (`1.0.32` / `24cfef5`)

- **Worker edge polish (`deploy/usaspending/src/index.ts`):** Enabled `GET || HEAD` on `publicDocs` (with `Cache-Control: no-store` on `/.well-known/openai-apps-challenge`), added `Allow: GET` on `/health` 405, moved `withinLocalLimit()` after method/body-size checks with `body`, added `sanitizeForwardHeaders(headers, env)`, and wrapped `catch` `explainUnavailable()` with `logToolCall()`.
- **Python date-trimming polish (`servers/usaspending-gov-mcp/src/usaspending_gov_mcp/server.py`):** Added `.strip()` to `_validate_date()` and `_dod_lag_note()` so padded ISO dates (`" 2026-12-01 "`) parse cleanly; added 2 offline regression tests in `tests/test_validation.py`.
- **Verification & Release:** Offline Python **2,066 passed, 415 skipped, 0 failed**; Worker **6 passed, 0 failed** (`tsc --noEmit` green); deployed `usaspending-mcp` to Cloudflare, rebuilt `origin-host` origin on `24cfef5`, published `usaspending-gov-mcp` `1.0.32` to PyPI, and verified live (`HEAD /privacy` 200, `POST /health` 405 `Allow: GET`, padded dates `isError: false`).

### 2026-12-15 8-MCP Read-Only P0/P1 Sweep (`1.0.31`)

- Audited `deploy/usaspending/src/` (`RollingBudget` DO, edge cache TTLs, header scrubbing) and probed live endpoints (`awards_last_updated`, `list_toptier_agencies`, `get_agency_overview`, `get_agency_awards`, `get_state_profile`, `get_naics_details`, `lookup_piid`, `search_recipients`, `get_glossary`, `search_awards` with string coercion and reversed dates, `get_award_detail`, and error-cache bypass).
- **Result:** **0 P0 / 0 P1 confirmed** (`check_hosted_health.py usaspending` ok, Origin ok).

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
