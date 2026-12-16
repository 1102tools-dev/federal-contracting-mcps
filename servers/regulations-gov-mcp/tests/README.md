# Test suite map

342 tests (223 offline, 119 live) organized into 6 topic modules. Each module
groups related regression suites and historical audit rounds; see
[../testing.md](../testing.md) for how to run them.

| File | Topics & consolidated origins | Tests | Live |
|---|---|---:|---:|
| `test_validation.py` | Foundational input validation and source checks | 51 | 5 |
| `test_content_and_guidance.py` | Content fixes (Eastern deadlines, posted counts, orgs, subtypes, facets, comment text), deadline source guidance, workflow & recovery guidance (2.0.3–2.0.7) | 54 | 0 |
| `test_credentials_and_errors.py` | Credential presence/setup (`get_access_status`), credential & payload redaction, and government-side outage/rate-limit messages (2.0.10) | 32 | 0 |
| `test_hosted.py` | Hosted compact output, publisher configuration, tool contracts, pacing, and hourly budget | 23 | 0 |
| `test_audit_regressions.py` | Round 7 pagination/limits/deadlines, Dec 2026 silent-error audit (2.0.11), and Round 2 audit fixes (REG-1/3/4/5/7) | 53 | 4 |
| `test_property_and_live.py` | Round 4 property validation & live source audit, plus Round 8 `live_smoke` anchors | 129 | 110 |
| **Total** | | **342** | **119** |

Live tests need `REGULATIONS_LIVE_TESTS=1` and `REGULATIONS_GOV_API_KEY`.
`conftest.py` paces them and resets the shared HTTP client between tests. Run
the small one-call-per-test live set with `pytest -m live_smoke`.

- `fixtures/` holds saved API responses used by the offline content tests;
  `test_content_and_guidance.py` labels the few synthetic cases.
- `scenarios/` holds standalone scenario scripts from early rounds (not pytest).
