# Test suite map

342 tests (223 offline, 119 live). Files are named by the audit round or fix
release that produced them, so each test traces back to its fix in git history.
[../testing.md](../testing.md) explains how to run them.

| File | Origin and purpose | Tests | Live |
|---|---|---|---|
| `test_access_status.py` | Credential presence, setup guidance, tool-only output | 9 | 0 |
| `test_audit_r7.py` | Round 7: ascending deadlines, pagination, API limits, and validation | 27 | 4 |
| `test_audit_r8.py` | Round 8: one-call-per-test live anchors | 4 | 4 live_smoke |
| `test_content_fixes.py` | 2.0.3: Eastern deadlines, posted counts, organizations, subtypes, page ceiling, facets, type filter, comment text, and hints | 35 | 0 |
| `test_credential_redaction.py` | Credential and error-payload redaction | 6 | 0 |
| `test_hosted_directory.py` | Compact output, hosted publisher configuration, and tool contracts | 14 | 0 |
| `test_hosted_throughput.py` | Hosted pacing, budget, and throughput contract | 9 | 0 |
| `test_government_messages.py` | 2.0.10: clearer government-side outage and rate-limit messages | 17 | 0 |
| `test_round_4.py` | Round 4 property validation and live source audit | 125 | 106 |
| `test_silent_error_audit.py` | 2026-12-14 Silent-Error Audit & Fixes (2.0.11): null bodies, pagination, org short-circuit, facets, 401/403/3xx, validation, HTTP release header & logging | 20 | 0 |
| `test_audit_fixes_20261214.py` | 2026-12-14 Round 2 audit fixes (REG-1, REG-3, REG-4, REG-5, REG-7) | 6 | 0 |
| `test_validation.py` | Foundational input validation and source checks | 51 | 5 |
| `test_ordinary_recovery_guidance.py` | 2.0.7: filter and date fix-it guidance; unexpected errors stay unexpected | 3 | 0 |
| `test_deadline_source_guidance.py` | 2.0.5: deadlines labeled as source metadata, with notice links for verification | 9 | 0 |
| `test_workflow_content_audit.py` | 2.0.4: workflow recovery guidance and unknown organizations | 7 | 0 |
| **Total** | | **342** | **119** |

Live tests need `REGULATIONS_LIVE_TESTS=1` and `REGULATIONS_GOV_API_KEY`.
`conftest.py` paces them and resets the shared HTTP client between tests. Run
the small one-call-per-test live set with `pytest -m live_smoke`.

- `fixtures/` holds saved API responses used by the offline content tests;
  `test_content_fixes.py` labels the few synthetic cases.
- `scenarios/` holds standalone scenario scripts from early rounds (not pytest).
