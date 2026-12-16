# Test suite map

507 tests (385 offline, 122 live). Tests are organized by topic, with each
consolidated module preserving the full history of audit and release regressions.
[../testing.md](../testing.md) explains how to run them.

| File | Topics and origin | Tests | Live |
|---|---|---:|---|
| `test_validation.py` | Input validation (query shapes, education levels, price/experience bounds), stdio worksite recovery, 2026-12-14 silent-error regressions (1.0.25), and Round 2 fixes (CALC-1 ReDoS, CALC-4 non-int `doc_count`) (formerly `test_validation.py`, `test_sdk_worksite_recovery.py`, `test_silent_errors_2026_12.py`, `test_calc_audit_fixes.py`) | 154 | 8 live |
| `test_rates_and_matching.py` | Cross-field population, grade-specific verdicts, literal-colon exact titles, suggestion count uncertainty, vendor rate cards & whole-word vendor discovery, and Oct 2026 content/API comparison regressions (formerly `test_e2e_audit_2026_10.py`, `test_content_fixes_2026_10.py`, `test_grade_specific_comparison.py`, `test_literal_colon_exact_title.py`, `test_suggestion_count_uncertainty.py`, `test_vendor_card_description.py`, `test_vendor_whole_word.py`) | 69 | 13 live |
| `test_live_and_property.py` | Round 5 live audit & Hypothesis property suite, Round 6 filter/paging fixes, and Round 7 one-call-per-test live smoke anchors (formerly `test_round_5.py`, `test_round_6.py`, `test_audit_r7.py`) | 239 | 101 live (4 live_smoke) |
| `test_http_and_errors.py` | HTTP response handling, upstream error regressions, and plain government-side error messages (formerly `test_http.py`, `test_government_messages.py`) | 19 | 0 |
| `test_hosted_and_pacing.py` | Request pacing, concurrency, hosted response-cache safeguards, and 1-request-per-call hourly budget contract (formerly `test_throughput.py`, `test_response_cache_hosted.py`, `test_hosted_budget_contract.py`) | 26 | 0 |

Separate hosted Worker tests are not included in this count.

Live tests need `GSA_CALC_LIVE_TESTS=1` (no API key). `conftest.py` paces them
and resets the shared HTTP client between tests. Run the small
one-call-per-test live set with `pytest -m live_smoke`.

- `fixtures/` holds saved GSA responses used by the offline regressions.
- `scenarios/` holds standalone scenario scripts from early rounds (not pytest).
