# Test suite map

2,568 tests (2,153 passed offline, 415 skipped offline: 379 live-gated plus 36 skipped when optional `_real_responses.json` is absent), counted including
parametrized cases, organized into 15 topic modules. See [../testing.md](../testing.md) for how to run them.

| File | Topics & consolidated origins | Tests | Live-gated |
|---|---|---:|---:|
| `test_validation.py` | Foundational input validation (incl. padded dates / `_dod_lag_note`) and live smoke checks | 64 | 10 |
| `test_input_density.py` | Round 5 density sweep: every input field on every tool | 415 | 0 |
| `test_property_fuzzing.py` | Round 8 property-based and live cases | 69 | 10 |
| `test_v0_3_features.py` | v0.3 expansion from 17 to 55 tools | 1,244 | 75 |
| `test_search_and_entity_families.py` | Search-family & entity-family fixes (1.0.1), IDV numeric/PIID ID forms, program-number filters, and PSC family description check | 123 | 12 |
| `test_content_and_scope.py` | Content corrections and scope guidance (1.0.13–1.0.22: E2E scope, fiscal-year new awards, cumulative subawards, federal-account programs/FYs, retired NAICS, award date windows) | 134 | 4 |
| `test_errors_and_sdk.py` | Government-side error wording / rate-limit guidance (1.0.27) and MCP SDK 2.3 input-error guidance (1.0.23) | 20 | 0 |
| `test_hosted.py` | Hosted HTTP application (`X-1102tools-Release`), hosted response cache, and tool profile selection | 17 | 0 |
| `test_hosted_edition.py` | Hosted edition tool list (23 tools hosted, 55 local) and hosted-only behavior | 39 | 0 |
| `test_copy.py` | Hosted local contracts copy answering before the live API | 32 | 0 |
| `test_edge_ttl.py` | Edge cache cap for the freshness tool | 1 | 0 |
| `test_plain_errors.py` | Plain-words errors (2026-12-19): government refusals and the upstream-status header, 404/400 wording, no codes, argument problems | 15 | 0 |
| `test_throughput.py` | Request throughput and pacing (referenced by `docs/usaspending-throughput.md`) | 9 | 0 |
| `test_audit_regressions.py` | Round 11 live anchors, Dec 2026 silent-error audit regressions (#5–#13), and Round 2 P0–P2 audit fixes (USA-2 through USA-8) | 125 | 7 |
| `test_live_audit.py` | Rounds 6 and 7 deep live audits across all 55 tools (chained IDs, IDV child modes, sorting, paging) | 261 | 261 |
| **Total** | | **2,568** | **379** |

Live tests need `USASPENDING_LIVE_TESTS=1` (the API is keyless), are paced
1-2 s apart by `conftest.py`, and the minimal anchor set runs via
`pytest -m live_smoke` (~10 calls).

- `scenarios/` holds standalone scenario scripts (not pytest; kept from early rounds).

List the tests without running live checks:

```bash
USASPENDING_LIVE_TESTS=0 uv run --project servers/usaspending-gov-mcp pytest --collect-only -q servers/usaspending-gov-mcp/tests
```
