# Test suite map

574 tests (456 offline, 118 live-gated), counted by pytest collection
including parametrized cases. Organized into 8 topic-based modules; section
headers inside each module preserve the origin of every historical audit round
and fix release. [../testing.md](../testing.md) explains how to run them.

| File | Topic and historical coverage | Tests | Live |
|---|---|---|---|
| `test_validation.py` | Input validation (titles, chapters, dates, citations), forgiving dates & clause alternates (`1.1.15`), SDK error recovery (`1.1.2`), and government-side failure wording (`1.0.27`) | 169 | 13 live |
| `test_search_and_versions.py` | Round 6 live & offline audit: version dates, search semantics, structure walking against production | 138 | 93 live |
| `test_tools_and_audits.py` | Tool behavior & audit regressions: Title 48 chapter coverage & XML tables/appendices (`1.0.2`), mocked tool wave (`1.1.0`), 2026-12-14 silent-error audit regressions, and 2026-12-21 search counts and plain search headings | 134 | 7 live |
| `test_definitions_and_content.py` | FAR/DFARS/COTS/COR & numbered 2.101 subtype definitions, Section 508 timelines, 2016 snapshot comparisons, missing-source guidance, and content research regressions (rounds 2–5, Oct 10 e2e) | 37 | offline |
| `test_xml_and_fixtures.py` | Real eCFR XML fixtures (`fixtures/ecfr_xml/`): lossless text/table/footnote/scientific-notation parsing, pagination reassembly, and all 253 FAR 2.101 definitions (rounds 1.1.0 & 1.1.8) | 35 | offline |
| `test_hosted_runtime.py` | Hosted HTTP transport, response cache, XML cache, and shared pacing/throughput budgets | 32 | offline |
| `test_plain_errors.py` | Plain-words errors (2026-12-19): missing-section guidance, refusals, no codes or request echoes, argument problems; reserved chapters, parts and sections, removed sections, and other-title clause cites (2026-12-21); reserved parts in get_cfr_structure and list_sections_in_part | 24 | offline |
| `test_live_smoke.py` | Minimal one-call-per-test live contract anchors (`pytest -m live_smoke`, Round 7) | 5 | 5 live_smoke |

Live tests need `ECFR_LIVE_TESTS=1` or `MCP_LIVE_TESTS=1` (no API key), are paced automatically by `conftest.py` (which
also resets the cached async client per test so batched live runs cannot hit
the closed-event-loop trap), and the minimal one-call-per-test anchor set
runs via `pytest -m live_smoke`.

- `fixtures/` holds saved eCFR responses (XML text and JSON history) used by the offline tests.
- `scenarios/` holds standalone scenario scripts (not pytest; retained for
  reproducibility of early rounds).
