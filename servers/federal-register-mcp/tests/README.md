# Test suite map

334 collected tests (229 offline, 105 live-gated), counted by pytest collection
including parametrized cases. Files are named by the audit round or fix release
that produced them; keep those names so each test traces back to its fix in
git history. [../testing.md](../testing.md) explains how to run them.

| File | Origin and purpose | Tests | Live |
|---|---|---|---|
| `test_validation.py` | Foundational input validation: document numbers, dates (incl. whitespace trimming), agency slugs, facets, FAR case truncation notes | 78 | 13 live |
| `test_round_5.py` | Round 5 live audit: search semantics, facets, public inspection against production | 105 | 78 live |
| `test_round_6.py` | 1.0.1 fix-wave regressions: pre-2011 document numbers rejected (17-year lockout), open_comment_periods sorted descending and dropped soonest-closing docs, FAR-case history returned partial sets | 46 | 5 live |
| `test_audit_r7.py` | Round 7 super-cycle: one-call-per-test live anchors (FAR Case 2017-016 completeness, 2005 documents reachable, close dates ascending) | 4 | 4 live_smoke |
| `test_round_8.py` | 1.0.13 content-test regressions and direct government API comparisons | 30 | 5 live |
| `test_round_9.py` | 1.0.14 MCP-pipeline regressions: disclose partial comment scans, preserve FAR lower-bound metadata, distinguish scan completeness from returned limits | 4 | 0 |
| `test_deadline_source_round6.py` | 1.0.15 real reopening metadata/DATES mismatch: zero/nonzero guidance and accurate-source count/date/sort control | 3 | 0 |
| `test_sdk23_guidance.py` | 1.0.17 ordinary validation guidance, supported recovery, direct helper compatibility and unexpected-fault classification | 6 | 0 |
| `test_government_errors_1027.py` | 1.0.21 / 1.0.22 government-side error wording, rate limits, and visible 400/404 `ToolError` guidance | 16 | 0 |
| `test_audit_20261214.py` | **2026-12-14 Silent-Error Audit & Fixes (1.0.22):** PI acronym boundary matching, `includes_sub_agencies: false` warning note, Eastern-time `open_comment_periods`, container type guards, `_data_version()` resilience, null JSON fields, batch bare-dict guard, doc-number/list/CFR/FAR-page validation | 14 | 0 |
| `test_audit_fixes_20261214.py` | 2026-12-14 Round 2 audit fixes (FR-1, FR-3, FR-5, FR-7) | 6 | 0 |
| `test_http.py` | Hosted HTTP tool catalog, request guards, and `X-1102tools-Release` header | 4 | 0 |
| `test_response_cache_hosted.py` | Hosted response caching, expiry, and issue-date invalidation | 9 | 0 |
| `test_throughput.py` | Shared pacing, cross-process serialization, and budgets | 9 | 0 |

Live tests need `FR_LIVE_TESTS=1` (no API key), are paced automatically by `conftest.py` (which
also resets the cached async client per test so batched live runs cannot hit
the closed-event-loop trap), and the minimal one-call-per-test anchor set
runs via `pytest -m live_smoke`.

- `scenarios/` holds standalone scenario scripts (not pytest; retained for
  reproducibility of early rounds).
