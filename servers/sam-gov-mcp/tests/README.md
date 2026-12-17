# Test suite map

1,218 tests (844 offline, 374 live) organized into 7 topic modules. Each module
groups related regression suites and historical audit rounds; see
[../testing.md](../testing.md) for how to run them.

| File | Topics & consolidated origins | Tests | Live |
|---|---|---:|---|
| `test_validation.py` | Foundational input-validation suite | 81 | 7 live |
| `test_input_density.py` | Round 5 density sweep (every tool, every parameter) | 375 | offline |
| `test_property_fuzzing.py` | Round 7 Hypothesis property suite | 133 | offline |
| `test_features_and_sba.py` | v0.4 features (subawards, FH, deleted awards) and SBA certification codes (`A6`/`XX`/`JT`/`A4`/`A9`/`A0`) | 293 | 129 live |
| `test_credentials_and_errors.py` | Missing-key guidance, credential redaction, access status, government-side error wording, and Round 4 recovery | 43 | offline |
| `test_audit_regressions.py` | Rounds 9–11 audit regressions (reps-and-certs casing, paced live anchors, Dec 2026 silent-error & parity fixes) | 58 | 3 `live_smoke` |
| `test_live_audit.py` | Round 6 live audit (WAF, casings, live semantics) | 235 | 235 live |
| **Total** | | **1,218** | **374 live** |

These totals cover this Python package only. The keyless hosted mirror in
`deploy/sam-gov` has its own 227-test Worker suite and 120-test Origin sync/origin suite documented in
[../testing.md](../testing.md).

Live tests need `SAM_LIVE_TESTS=1` plus `SAM_API_KEY`, are paced 2-4 s apart
by `conftest.py`, and the small anchor set runs via `pytest -m live_smoke`.
Know your key's daily quota before a full live pass.

- `scenarios/` holds standalone scenario scripts (not pytest; retained for
  reproducibility of early rounds).
- `live_audit/` holds the paced live-probe harness behind round 10; it spends
  real quota and is documented in its own README.
