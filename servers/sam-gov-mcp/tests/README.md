# Test suite map

1,218 tests (844 offline, 374 live). Files are named by the audit round or
purpose that produced them, so each test traces back to its fix in git
history. [../testing.md](../testing.md) explains how to run them.

| File | Origin | Tests | Live |
|---|---|---|---|
| `test_validation.py` | Foundational input-validation suite | 81 | 7 live |
| `test_density_r5.py` | Round 5 density sweep (every tool, every param) | 375 | offline |
| `test_live_audit_r6.py` | Round 6 live audit (WAF, casings, live semantics) | 235 | live |
| `test_round_7.py` | Round 7 Hypothesis property suite | 133 | offline |
| `test_round4_recovery.py` | Ordinary date/code recovery and unexpected-source control | 3 | offline |
| `test_v0_4_features.py` | v0.4 expansion (subawards, FH, deleted awards) | 278 | 123 live |
| `test_sba_business_type.py` | SBA certification code fix (A6/XX/JT/A4/A9/A0) | 15 | 6 live |
| `test_audit_r9.py` | Round 9 documented-shape replays (reps-and-certs casing) | 17 | offline |
| `test_audit_r10.py` | Round 10 paced live campaign regressions | 11 | 3 `live_smoke` |
| `test_credential_guidance.py` | 1.0.7 host-neutral missing-key guidance | 6 | offline |
| `test_credential_redaction.py` | Credential redaction in request failures | 5 | offline |
| `test_access_status.py` | Credential readiness and model-visible failure contract | 8 | offline |
| `test_clear_error_messages.py` | 1.0.18 government-side error wording and unreadable-200 handling | 21 | offline |
| `test_audit_r11.py` | Dec 14, 2026 silent-error audit & parity regressions (Round 11) | 30 | offline |

These totals cover this Python package only. The keyless hosted mirror in
`deploy/sam-gov` has its own 206-test Worker suite and 114-test Origin sync/origin suite documented in
[../testing.md](../testing.md).

Live tests need `SAM_LIVE_TESTS=1` plus `SAM_API_KEY`, are paced 2-4 s apart
by `conftest.py`, and the small anchor set runs via `pytest -m live_smoke`.
Know your key's daily quota before a full live pass.

- `scenarios/` holds standalone scenario scripts (not pytest; retained for
  reproducibility of early rounds).
- `live_audit/` holds the paced live-probe harness behind round 10; it spends
  real quota and is documented in its own README.
