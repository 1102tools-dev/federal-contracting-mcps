# SAM.gov MCP: Testing

1,218 regression tests for the local 20-tool package: 844 run offline on every release, and 374 call the live SAM.gov APIs when you turn them on with your own key.

## What is tested

All 20 local tools, called through the MCP pipeline the way Claude or ChatGPT calls them (`mcp.call_tool`), not by calling the Python functions directly.

- **Input checks.** UEI and CAGE formats, NAICS, PSC, set-aside and business-type codes, country codes, date formats per API (MM/dd/yyyy for Contract Awards, yyyy-MM-dd for Subawards), the one-year Opportunities date span, page limits, and empty or misspelled parameters. Unknown parameters are rejected instead of silently ignored. Bad input gets a specific message saying how to fix it.
- **Right answers, not just valid ones.** Live tests check that filters actually filter (state, NAICS, set-aside, classification, agency, and more), that exact PIID, CAGE, solicitation number and FAIN lookups round-trip, and that paging returns the records it claims to.
- **SAM.gov API quirks.** Parameter casings the API silently ignores (for example `PIID` vs `piid` on Subawards), `exclusionName` vs `entityName`, `offset` meaning a page number on Opportunities and Contract Awards, the 400,000-record paging ceiling on Contract Awards, past-the-end pages that return a stray record or hang, and error bodies sent with HTTP 200.
- **Reps and certs.** Summary mode returns the entity's real FAR and DFARS answers, checked against documented and live response shapes.
- **SBA certifications.** 8(a), HUBZone and other SBA certification codes go through `sbaBusinessTypeCode`, so searches don't silently return zero.
- **Response shapes.** Null, string and single-record responses from SAM.gov are normalized instead of crashing.
- **Your key.** Missing, expired and rate-limited keys return clear guidance, and the key value never appears in tool output or errors.
- **Request pacing.** Shared pacing and `Retry-After` handling across processes.

The hosted 6-tool edition has its own 185-test suite and testing log in [../../deploy/sam-gov/testing.md](../../deploy/sam-gov/testing.md). Earlier October 2026 content audit results are in the [October 10, 2026 release record](../../docs/releases/2026-10-10-content-audit.md).

## How to run the tests

From `servers/sam-gov-mcp`:

```sh
uv run pytest                                                        # offline suite, no key needed
SAM_LIVE_TESTS=1 SAM_API_KEY=your-key uv run pytest                  # add live tests
SAM_LIVE_TESTS=1 SAM_API_KEY=your-key uv run pytest -m live_smoke    # small live anchor set (~10 calls)
```

Live tests are paced 2-4 seconds apart, but a full live pass needs hundreds of calls. A personal key with no SAM role gets about 10 requests a day, so a full pass realistically needs a federal or system-account key. `SAM_TEST_UEI` sets the UEI used by one live lookup test. See [tests/README.md](tests/README.md) for what each test file covers, and [tests/live_audit/README.md](tests/live_audit/README.md) for the separate paced probe harness.

## Known limits

- **Your key's daily limit applies.** From 10 a day (non-federal, no SAM role) to 10,000 a day (federal system account). Keys expire every 90 days.
- **Public REST APIs only.** OASIS+ and login-required transactional endpoints are not covered. Behavior on the 10,000-a-day system-account plan has not been observed.
- **Contract Awards paging stops at 400,000 records** (offset x limit), so only the first 400,000 records of any result can be paged.
- **Contract Awards history reaches back to FY1970**, but volumes thin out before 1980.
- **A UEI can return more than one registration record.**
- **Hosted edition is not a full archive.** It serves notices that remain active in SAM.gov's public file, including some from earlier fiscal years. Archived notices and attachment contents are not included; results link to the notice on sam.gov.
- **Hosted keyword search is literal.** A keyword hit is not the same as a good fit; read the full notice.
- **Source data can be incomplete or contradictory.** Some notices have blank descriptions, missing work locations, unclear time zones on deadlines, or deadlines that differ between the data field and the notice text. The server reports what SAM.gov publishes and does not fill gaps.
- **Notice amounts are not obligations.** Estimated values and award amounts in notices are not verified spending; use USAspending for that.

## December 14, 2026 — Silent-Error Audit & Regression Round (Round 11)

### Scope
Full read-only silent-error audit of `src/sam_gov_mcp/` (`server.py`, `_pacing.py`, `constants.py`, `__init__.py`, `pyproject.toml`, `readme.md`) cross-checked against the hosted Worker (`deploy/sam-gov/`). All 9 silent-error findings and parity items were fixed with 30 new regression tests in `tests/test_audit_r11.py` plus updated empty-UEI/CAGE assertions in `tests/test_density_r5.py` (806 → 844 offline tests passing, 374 live-gated skipped).

### Bugs fixed & regression tests
1. **`vendor_responsibility_check` multi-record UEIs & SBA lapsed certifications (`server.py`):** Iterates all `entityData` records instead of only `[0]`, emits `MULTIPLE_ENTITY_RECORDS` / `totalEntityRecords` / `additionalRegistrations`, guards non-dict business-type entries, and adds `certificationExitDate` lapsed detection (`SBA_CERTIFICATION_LAPSED`, `sbaCertificationStatus`).
   - Tests: `test_vendor_check_inspects_all_entity_records_and_flags_multiple`, `test_vendor_check_flags_lapsed_sba_certification_and_handles_non_dict_types`
2. **`vendor_responsibility_check` exclusion paging truncation & false clears (`server.py`):** Passes `size="100"`, flags `EXCLUSION_RESULTS_TRUNCATED` when `total > len(records)`, and emits `EXCLUSION_SHAPE_UNEXPECTED` instead of `NO_EXCLUSIONS_ON_RECORD` when `total > 0` with empty `excludedEntity` or unrecognized response shapes.
   - Tests: `test_vendor_check_flags_exclusion_truncation`, `test_vendor_check_never_false_clears_on_missing_or_empty_exclusion_shape`
3. **`_get` empty 200 & Content-Type JSON mismatches (`server.py`):** Lowercases `content-type`, parses JSON object bodies starting with `{` under non-`json` content types, and raises `ToolError(_UNREADABLE)` on empty or non-JSON 200 bodies instead of returning `{"raw_response": ...}`.
   - Tests: `test_get_parses_uppercase_application_json`, `test_get_parses_text_plain_json_object`, `test_get_raises_unreadable_on_empty_200_body`, `test_get_raises_unreadable_on_malformed_brace_text_plain_200`
4. **`search_opportunities` `agency_keyword`, `zip_code`, and `response_deadline` (`server.py`):** Uses `_as_list`, `.strip()`s `agency_keyword`, emits a truncation `_note` when filtering a partial page, limits `zip_code` zero-padding to `int` inputs, and rejects reversed `response_deadline_from > response_deadline_to`.
   - Tests: `test_opportunities_agency_keyword_adds_truncation_note_and_handles_single_dict`, `test_opportunities_whitespace_agency_keyword_ignored`, `test_opportunities_zip_only_pads_int_not_short_string`, `test_opportunities_rejects_reversed_response_deadline`
5. **Empty UEI/CAGE consistency (`server.py`, `tests/test_density_r5.py`):** `lookup_entity_by_uei("")`, `lookup_entity_by_cage("")`, and `check_exclusion_by_uei("")` now raise `UserInputError` instead of returning silent `totalRecords: 0`.
   - Tests: `test_uei_empty_lookup_entity_by_uei_raises`, `test_uei_whitespace_lookup_entity_by_uei_raises`, `test_uei_empty_check_exclusion_raises`, `test_uei_whitespace_check_exclusion_raises`, `test_cage_invalid_lookup_entity_by_cage`
6. **Shared `include_sections` validation (`server.py`):** `_normalize_entity_sections()` validates against `constants.ENTITY_SECTIONS`, rejects `[]`, and auto-prepends `entityRegistration` across `lookup_entity_by_uei`, `lookup_entity_by_cage`, and `search_entities`.
   - Test: `test_entity_tools_validate_include_sections_and_prepend_registration`
7. **`get_entity_reps_and_certs` & `get_entity_integrity_info` (`server.py`):** Adds `_note_if_no_public_record` on empty results, preserves `financialAssistanceResponses` and `pdfLinks`, and uses `_as_list` on `listOfAnswers`.
   - Tests: `test_reps_and_certs_and_integrity_add_public_only_note_on_empty`, `test_reps_and_certs_preserves_financial_assistance_pdf_links_and_single_dict_answer`
8. **Input validation gaps (`server.py`):** Enforces finite numeric `[min,max]` (`min <= max`) in `_validate_bracket_range()`, `start <= end` on bracket and subaward date ranges, non-empty NAICS tokens (rejects bare `~`/`!`), `offset * limit < 400_000` ceiling guard, whitespace-stripping via `_clean_text()`, and WAF/length checks in `search_deleted_awards`.
   - Tests: `test_dollars_obligated_rejects_malformed_and_reversed_ranges`, `test_reversed_bracket_date_ranges_and_subaward_dates_rejected`, `test_contract_awards_rejects_bare_operator_naics`, `test_contract_awards_guards_400k_ceiling`, `test_whitespace_filters_omitted_and_deleted_awards_validates_control_chars`
9. **Federal Hierarchy normalization, `list_tools()` schema, and hosted parity (`server.py`, `constants.py`):** `_normalize_fh_response` fills missing `totalrecords`/`orglist` with `_note`; `_forbid_extra_params_on_all_tools` refreshes `tool.parameters` so `list_tools()` emits `additionalProperties: false`; added `ESB` and `NONE` to `SET_ASIDE_CODES` and marked `A4` as `(No longer Active)`.
   - Tests: `test_normalize_fh_response_handles_empty_dict`, `test_list_tools_emits_additional_properties_false`, `test_constants_parity_set_aside_and_sba_a4`

### Suggested next tests for future agents
1. **Live SAM.gov Entity v3 2–5 digit NAICS probe:** Verify with a real `SAM_API_KEY` whether live SAM.gov Entity v3 accepts 2–5 digit `primaryNaics`/`naicsCode` prefixes or silently returns 0 (the hosted Worker now supports prefix range matching; local still forwards 2–6 digits verbatim).
2. **`vendor_responsibility_check` partial-failure tests:** Add offline tests where step 1 (entity) succeeds and step 2 (exclusion) raises 429/5xx/timeout (and vice versa) to confirm no partial-clear response can leak.
3. **Live smoke rerun (`pytest -m live_smoke`):** When a federal/system key is available, re-run live smoke tests to confirm `ESB`/`NONE` set-asides and `include_sections` normalization against live SAM.gov endpoints.

## December 14, 2026 — Round 2 P0–P2 Audit Maintenance (`1.0.20` / hosted `1.3.17`)

- Synced `_pacing.py` from `shared/federal_api_pacing.py` (`SHR-4`), hardened hosted Worker tools/alerts/exclusions/Explorer API (`deploy/sam-gov/src/`) and `scripts/load_sam_opportunities.py`, and updated `deploy/sam-gov/tools-contract.json`.
- **Verification:** Python offline suite **844 passed, 374 skipped, 0 failed**; Worker `deploy/sam-gov` **195 passed, 0 failed**; `tests/test_sam_loader.py` and shared `deploy/shared/edge.test.ts` (**43 passed**) all green.

## History

Earlier audit rounds and fixes are in this file's git history and in [changelog.md](changelog.md). The Round 10 paced live campaign referenced in the tests is in this file's git history.
