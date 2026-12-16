# Test suite map

334 collected tests (229 offline, 105 live-gated), counted by pytest collection
including parametrized cases. Organized into 6 topic-based modules; section
headers inside each module preserve the origin of every historical audit round
and fix release. [../testing.md](../testing.md) explains how to run them.

| File | Topic and historical coverage | Tests | Live |
|---|---|---|---|
| `test_search_and_facets.py` | Search semantics, facets, public inspection, content-test regressions, and direct government API comparisons (Rounds 5 & 8) | 135 | 83 live |
| `test_validation.py` | Input validation (document numbers, dates incl. whitespace trimming, agency slugs, facets, FAR case truncation notes), SDK 2.3 error recovery (`1.0.17`), and government-side error wording (`1.0.21`/`1.0.22`) | 100 | 13 live |
| `test_workflows_and_deadlines.py` | Pre-2011 document numbers, `open_comment_periods` scan/sorting/disclosures, deadline metadata vs `DATES` verification, and `far_case_history` completeness (Rounds 6, 9 & deadline-source) | 53 | 5 live |
| `test_hosted_runtime.py` | Hosted HTTP transport & `X-1102tools-Release` header, response caching & issue-date invalidation, and shared pacing/throughput budgets | 22 | offline |
| `test_audit_regressions.py` | 2026-12-14 silent-error & Round 2 audit regressions (PI acronym boundaries, `includes_sub_agencies: false` note, Eastern-time rollover, container guards, FR-1/3/5/7) | 20 | offline |
| `test_live_smoke.py` | Minimal one-call-per-test live contract anchors (`pytest -m live_smoke`, Round 7) | 4 | 4 live_smoke |

Live tests need `FR_LIVE_TESTS=1` (no API key), are paced automatically by `conftest.py` (which
also resets the cached async client per test so batched live runs cannot hit
the closed-event-loop trap), and the minimal one-call-per-test anchor set
runs via `pytest -m live_smoke`.

- `scenarios/` holds standalone scenario scripts (not pytest; retained for
  reproducibility of early rounds).
