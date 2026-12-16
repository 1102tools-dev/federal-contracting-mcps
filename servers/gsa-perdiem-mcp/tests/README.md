# Test suite map

623 tests: 356 offline and 267 live-gated. Tests are organized by topic (keeping
distinct `autouse` fixture scopes cleanly separated), with each consolidated module
preserving the full history of audit and release regressions.
[../testing.md](../testing.md) explains how to run them.

| File | Topics and origin | Tests | Live-gated |
|---|---|---:|---:|
| `test_validation.py` | Input validation, API response handling, Round 7 rate-area/OCONUS regressions, SDK 2.3 input guidance, Oct 2026 content/split-trip fixes, and 2026-12-14 silent-error regressions (#5–#14) (formerly `test_validation.py`, `test_audit_r7.py`, `test_sdk23_input_guidance.py`, `test_silent_error_audit.py`, `test_content_e2e_20261010.py`) | 233 | 11 |
| `test_city_resolution.py` | City and county resolution, including whole-part composite name matching (fixture-backed) | 38 | 0 |
| `test_city_local.py` | Bundled local city-only resolution (no upstream GSA calls) | 9 | 0 |
| `test_snapshot.py` | Bundled ZIP/state/M&IE data, notes, and seasonal-month corrections | 44 | 0 |
| `test_builder.py` | Snapshot builder integrity, cache revalidation (PD-2), and GSA source-page fiscal-year discovery (formerly `test_builder.py`, `test_build_snapshot.py`, `test_discover_sources.py`) | 18 | 0 |
| `test_hosted_and_pacing.py` | Hosted key handling, bundled data status, directory contract, and shared/hosted request pacing (formerly `test_access_status.py`, `test_directory_contract.py`, `test_hosted_throughput.py`, `test_pacing.py`) | 19 | 0 |
| `test_credential_redaction.py` | Credential redaction across errors and logs | 6 | 0 |
| `test_live_api.py` | Round 6 production GSA Per Diem API matrix and Round 8 live smoke anchors (formerly `test_live_audit_r6.py`, `test_audit_r8.py`) | 244 | 244 |
| `test_live_parity.py` | Bundled data vs the live GSA API (pinned by CI `data-refresh.yml`) | 12 | 12 |

Live tests need `MCP_LIVE_TESTS=1` and `PERDIEM_API_KEY`, and are paced
automatically by `conftest.py` (which also resets the cached HTTP client per
test so batched live runs work). The minimal one-call-per-test anchor set runs
with `pytest -m live_smoke`.

- `fixtures/` holds captured GSA city responses used as test inputs.
- `scenarios/` holds a standalone scenario script (not pytest; kept for
  reproducing early rounds).
