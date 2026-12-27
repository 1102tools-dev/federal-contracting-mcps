# Changelog

## 1.0.60 — 2026-12-27

- Hosted server only: a failed call's log line names the setting that was wrong and the type of mistake, never what was entered. The privacy notice says so, and says the hosted server asks USAspending.gov for every answer.

## 1.0.59 — 2026-12-27

- search_awards accepts any spelling of a sort field's case, spaces and punctuation (award_amount for Award Amount). Other names get an error that lists the choices.
- get_award_detail and search_subawards accept a bare contract number when exactly one award has it. When several do, the error lists them.

## 1.0.58 — 2026-12-22

- lookup_piid takes piids: up to 20 contract numbers in one call, each answered in order under lookups.
- search_awards, get_award_count, spending_over_time and spending_by_category take recipient_names: up to 10 names, matched as any of them, in one request.

## 1.0.57 — 2026-12-20

- Hosted: search_awards answers from the copy (12 of 12 compared answers matched live). When the copy is already busy, a question goes live after 1 second instead of waiting the full limit.

## 1.0.56 — 2026-12-20

- Hosted privacy notice says what the local version trades off.

## 1.0.55 — 2026-12-20

- Hosted: spending_by_transaction answers from the copy when live's rows are fully determined (8 of 8 matched live side by side); ties at a page edge, long text-sorted pages and slow searches go to live.

## 1.0.54 — 2026-12-20

- Hosted: autocomplete_naics answers from the copy when every match fits the limit (12 of 12 matched live side by side); otherwise it goes to live.

## 1.0.53 — 2026-12-20

- Hosted: answers that asked USAspending carry X-1102tools-Source-Ms (USAspending's own time) and X-1102tools-Wait-Ms (the wait for a pacer turn), for the public speed card.

## 1.0.52 — 2026-12-20

- Hosted: privacy notice says the copy answers many questions, not most.

## 1.0.51 — 2026-12-20

- Hosted: privacy notice says most answers now come from the 1102tools copy of USAspending's public award records, so those searches are never sent to USAspending.

## 1.0.50 — 2026-12-20

- Hosted: autocomplete_cfda answers from the 1102tools copy, using USAspending's own assistance listing rows saved and checked against live (118 answers checked, 0 differ); searches whose order the copy cannot prove still go to USAspending live.

## 1.0.49 — 2026-12-20

- Hosted: grants, loans, direct payments and other assistance answer from the 1102tools copy in the tools already served from it (award counts, spending over time and by category, award search), refreshed daily; the copy's grants answers matched live USAspending in a side-by-side check.
- Hosted: autocomplete_glossary and autocomplete_funding_agency answer from the copy; anything whose order the copy cannot prove still goes to USAspending live.
- Hosted: sub-agency breakdowns in spending_by_category now always come from USAspending live (the copy had been returning them without codes and ids).

## 1.0.48 — 2026-12-20

- Hosted: while the 1102tools copy is down, answers that come straight from USAspending are paced for all users together (30 a minute), and a refusal from USAspending pauses them briefly with a plain message instead of retrying.

## 1.0.47 — 2026-12-20

- Hosted: agency lookup (autocomplete_awarding_agency), PSC lookup by code (autocomplete_psc) and the agency list (list_toptier_agencies) answer from the 1102tools copy of USAspending, after matching live answers. PSC description searches still read USAspending live.

## 1.0.46 — 2026-12-19

- Errors read as plain words with a next step, without HTTP codes, raw API responses or Python details: a wrong or missing argument says which setting and what it accepts; a missing award says to find it with search_awards or lookup_piid; a refusal from USAspending says it is on the government's side; an unexpected failure no longer shows its internal text; an unknown tool name says so plainly.
- Hosted: the government source's status for an error goes to the Worker in a header, so a refusal of the origin server's address (403) still falls back to Cloudflare.

## 1.0.45 — 2026-12-19

- Hosted: when USAspending refuses the origin server's own address (HTTP 403 Access Denied), calls are answered through Cloudflare instead of returning the error.

## 1.0.44 — 2026-12-19

- Hosted: calls from the maintainer's own tests and tools are left out of usage counts by a shared secret, not by app name.

## 1.0.43

Hosted only (tools, the PyPI package and local installs are unchanged): 120 tool calls a minute per connection address (was 20), and calls past that wait in line up to 30 seconds before any refusal, so a class sharing one school address waits a moment instead of being turned away.

## 1.0.42

Hosted only (tools, the PyPI package's answers and local installs are unchanged): when the origin's local contracts copy fails (an HTTP error or an unreadable reply) and the live API answers instead, the server writes one line to stderr naming the error type, never the request. Copy failures were only counted before.

## 1.0.41

Hosted only (tools and local behavior unchanged): answers from the local copy carry an X-1102tools-Data-Version header, so the edge cache drops answers older than the copy's newest data after a nightly rebuild.

Release evidence for October 10, 2026 is in the [release record](../../docs/releases/2026-10-10-content-audit.md).

## 1.0.40

The `get_award_count` description again says that `award_type` is accepted and ignored (counts always cover every award category), matching its inputs. It had said the tool does not accept `award_type`, which contradicted the listed parameter.

## 1.0.39

Hosted only: usaspending.1102tools.com now offers 23 tools, the ones people use (search_awards, get_award_detail, get_transactions, lookup_piid, awards_last_updated, search_subawards, search_recipients, spending_by_category, spending_over_time, get_idv_children, autocomplete_recipient, spending_by_transaction, get_award_count, get_idv_amounts, get_recipient_profile, get_idv_activity, autocomplete_psc, autocomplete_awarding_agency, autocomplete_naics, get_award_funding, get_recipient_children, get_award_subaward_count, list_toptier_agencies). The PyPI package and local installs are unchanged and keep all 55 tools. The hosted HTTP app decides this itself; no setting hides tools in a local install. A hosted call to one of the other 32 tools (an old chat, or a client's cached tool list) gets a normal answer pointing to the free local version instead of an error, labelled `X-1102tools-Answer: removed` and never kept at the edge. Hosted tool descriptions no longer point to tools the hosted server does not offer.

## 1.0.38

Hosted only (the PyPI package and local installs are unchanged; tools unchanged): the shared response cache finds expired entries without scanning every entry on each store. Each answer reports its remaining life in the origin cache as `X-1102tools-Edge-Ttl`, so the edge cache no longer keeps it longer on top of the origin's time; `awards_last_updated` is kept at the edge at most 60 seconds.

The hosted server checks its answer cache before asking the local copy (keyed by the copy's data version, with copy and live answers kept apart), waits at most 4 seconds for the copy on `search_awards` and `spending_over_time`, and sends a timed-out question straight to the live API for 6 hours or until the copy changes.

## 1.0.34

The hosted server can answer some calls from a local copy of USAspending's contract records, falling back to the live API whenever the copy cannot answer exactly. It ships switched off: no tool uses the copy until the origin server lists it. The local install and PyPI package are unchanged, and tool names, inputs and answers are unchanged.

## 1.0.32

Polish release. Strips leading/trailing whitespace in `_validate_date()` and aligns hosted Worker `HEAD` docs, `Allow: GET` on `/health` 405, `withinLocalLimit` ordering with JSON-RPC `id`, `sanitizeForwardHeaders`, and `logToolCall` on unavailable fallbacks.

## 1.0.31

Round 2 P0-P2 audit maintenance release. Caps `get_federal_account_program_activities` internal pagination at 5 pages / 25s wall-clock budget, enforces strict path/control-char allowlists and `page <= 1000` across paginated tools, accepts numeric internal IDs in award-depth tools, aligns `award_type_codes` guidance and `tools-contract.json`, wraps non-`ToolError` `RuntimeError`s in `_cached()`, propagates `X-1102tools-Provider-Retry-After`, adds Worker rolling-budget enforcement, and syncs `_pacing.py` and `_admission.py`.

## 1.0.30

Silent-error checkup across all 55 tools and the hosted Worker. `get_idv_children`, `get_transactions`, `get_award_funding`, and `search_subawards` now reject invalid or bare-PIID award IDs with guidance instead of returning empty lists; `search_awards` uppercases `award_ids` and strips padded whitespace keywords; `spending_by_transaction` and `spending_by_subaward_grouped` enforce required filters and valid ranges; `get_recipient_profile` and `get_recipient_children` enforce FY2008–current FY bounds; federal account snapshot/object-class/program-activity lookups add clear notes on empty responses; HTTP 4xx guidance survives MCP SDK 2.3+; and the hosted Worker adds 15-minute Edge L1 TTLs, release-header checks on `/mcp`, and bypasses caching on non-object arguments. Tool names, inputs and descriptions are unchanged.

## 1.0.29

The IDV tools accept the ids AI apps most often send. `get_idv_amounts`, `get_idv_funding`, `get_idv_funding_rollup` and `get_idv_activity` now take the numeric award id from `lookup_piid` or `search_awards`, and those four plus `get_idv_children` take a bare IDV PIID such as `GS00Q14OADU131` and answer for its IDV, saying so in `award_id_note`. A PIID shared by several IDVs gets a message naming them. Tool names, inputs and descriptions are unchanged.

## 1.0.28

Clearer error messages: when the government's API is down, slow or limiting requests, the message says so and how long to wait, and it no longer shows raw server text. Limits are unchanged. Tools and answers are unchanged.

## 1.0.27

The PyPI page now links to this server's 1102tools page, and the MCP registry entry lists the hosted endpoint. Tools and answers are unchanged.

## 1.0.26

Hosted cache counts on `/health` now cover real users only; 1102tools' own health checks and release checks are counted separately under `monitor`.

## 1.0.25

The award search and spending tools can now filter grants, loans, and other assistance by assistance listing (CFDA) number, for example 93.778 for Medicaid. Undotted numbers like 93778 are accepted, and using the filter with contracts or IDVs returns a clear message. Seven tools gain the filter; the tool count is unchanged.

## 1.0.24

PSC autocomplete now directs partial families such as D3 to the hierarchy tool instead of suggesting unsupported prefix matches.

## 1.0.23

Input mistakes (for example, a bad recipient UEI, an unsupported page, or a missing date window) again return a specific message saying how to fix the request under MCP SDK 2.3, instead of a generic error. Unexpected failures stay masked. Tools and answers are unchanged.

## 1.0.22

Award-date answers now explain that a default date window matches awards active during it, not proof of an action inside the window, and point you to transaction search for actual dated activity. Four tool descriptions are corrected to match.

## 1.0.21

NAICS lookups now count genuinely retired codes separately from current codes left out only by your result limit, and suggest raising the limit to see the rest.

## 1.0.20

When you ask for a federal-account fiscal year the source does not have yet, the answer keeps USAspending's explanation of available years and suggests dropping the year and checking the returned `fy`.

## 1.0.19

Republishes the 1.0.18 content corrections under a new version after the 1.0.18 release stopped on a test timing issue. No tool changes from 1.0.18.

## 1.0.18

Federal-account program lists now say they span all reported years, carry no dollar amounts and ignore a requested fiscal year, and the tool fetches the full list (up to 2,000 records) with a completeness flag. Descriptions now note that agency budgetary resources have no mandatory/discretionary split and that account listings default to the latest available fiscal year.

## 1.0.17

Grouped subcontract (FFATA) totals are labeled as cumulative reported subawards for matching primes, not period rankings, with guidance for getting dated reports.

## 1.0.16

Annual new-award counts for a recipient now follow federal fiscal years. Recipient descriptions now say profiles and trends use the recipient hash, while subsidiaries use the parent UEI or DUNS.

## 1.0.15

Corrects the descriptions of IDV File C funding and submission periods to match what the source actually covers. No tool name or schema changes.

## 1.0.14

The 90-day DoD procurement delay note now also covers USACE, geographic and transaction searches, state summaries and new-award timelines. File C rollups and IDV summaries explain partial coverage, submission periods are labeled as a reporting calendar, and fiscal timeline buckets are labeled.

## 1.0.13

Agency and state queries default to the last completed fiscal year and say so. PIID lookups check exact contracts and IDVs and label ambiguous or fuzzy matches. Searches accept `date_type` (including new awards only), spending tools accept funding agency, competition and pricing filters, recent DoD results warn about the 90-day delay, and grouped subaward paging is fixed.

## 1.0.12

Hosted service only: the answer cache size can be raised with `MCP_RESPONSE_CACHE_MB` and `MCP_RESPONSE_CACHE_ENTRIES`. The PyPI package is unchanged.

## 1.0.11

Hosted service only: cached answers are tied to USAspending's last load date (checked at most every 15 minutes). Searches, totals, counts and details are kept 24 hours or until the next nightly load; if the date can't be read, the 1.0.10 times apply. The PyPI package is unchanged.

## 1.0.10

Hosted service only: repeat questions are answered from a bounded in-memory cache (reference lists, autocompletes and the state list 24 hours; award, IDV, recipient, agency and federal-account details 6 hours; searches, totals and counts 1 hour; the last-updated date 15 minutes). Errors are never cached. Off unless `MCP_RESPONSE_CACHE=1`, so the PyPI package is unchanged.

## 1.0.7

The hosted service and the PyPI package now build from the same source.

## 1.0.6

Fixes request-pacing locks that could stay held after a cancelled or failed request. Pacing intervals are unchanged ([issue #10](https://github.com/1102tools-dev/federal-contracting-mcps/issues/10)).

## 1.0.5

Published under the MCP Registry name `com.1102tools/usaspending-gov-mcp`. No tool changes.

## 1.0.4

Fixes concurrent requests in the same process. Adds an opt-in `acquisition-agent` tool profile with a stable 20-tool subset; the full 55 tools remain the default.

## 1.0.3

Safety release: every request waits at least 3 seconds after the last one, and `Retry-After` is honored without automatic retries.

## 1.0.2

No code changes; republished after the repository moved to the 1102tools-dev account.

## 1.0.1

Fixes 22 problems found by a live audit. `get_recipient_children` now works (it takes a UEI or DUNS); UEI filters on transaction search, newer assistance award codes, lowercase set-aside/competition/pricing codes and unfiltered category searches no longer return silently wrong data; `get_award_detail` rejects IDs that would change the request path. Adds `def_codes` filters and `hide_edge_cases` on `get_idv_activity`, removes sort options the API ignores, and documents that recipient name searches can include joint ventures and that an empty IDV child list can be a reporting gap.

## 1.0.0

Requires MCP Python SDK 2 (`mcp>=2.0.0,<3`). No tool changes. Claude Desktop `.mcpb` bundles are discontinued; install with `uvx`, `pip`, or Docker.

## 0.3.1

Fixes two federal-account tools: object classes now use the request method the API requires, and the fiscal-year snapshot takes the numeric `account_id`. Adds broader mock tests for the v0.3 tools.

## 0.3.0

Expands from 17 to 55 tools: subawards, recipient profiles and subsidiaries, agency depth, award funding rollups, transaction and geography search, IDV depth, autocomplete helpers, reference data and Treasury federal accounts. Fixes `list_states`, which would have failed on every call.

## 0.2.10

Adds property-based tests for every input check. No tool changes.

## 0.2.9

Adds a deeper live test set. No tool changes.

## 0.2.8

Fixes PSC filter-tree drill-downs, which failed on every non-empty path, and lets NAICS, PSC and other code lists accept numbers as well as text.

## 0.2.7

Adds 415 tests covering every input field on every tool. No tool changes.

## 0.2.3

`search_awards()` with no filters now returns an error instead of 25 unfiltered recent contracts, and empty or non-JSON responses from USAspending return a clear error.

## 0.2.2

Fixes nine silent wrong-data paths and four validation gaps: control characters, negative amounts, empty code lists and blank award IDs are now rejected before the request.

## 0.2.1

Misspelled parameter names now return an error instead of being silently ignored.

## 0.2.0

Hardening release: no-filter guards, bounded limits and pages, date validation, a two-character minimum for PSC/NAICS autocomplete, retired NAICS codes hidden by default (`exclude_retired=True`), and HTML error pages trimmed to their message.

## 0.1.2

Initial release with 17 tools covering award search, award detail, PIID lookup, PSC/NAICS autocomplete and agency reference data.
