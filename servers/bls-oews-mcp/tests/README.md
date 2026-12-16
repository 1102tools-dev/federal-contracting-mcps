# Test suite map

328 tests: 327 offline and 1 optional live parity check. Tests are organized by topic,
with each consolidated module preserving the full history of audit and release regressions.
[../testing.md](../testing.md) explains how to run them.

Every tool answers from the bundled OEWS release, so suites originally written
against the live API (rounds 6–8) run offline. `conftest.py` blocks all
network access except the one `live_parity` test.

| File | Topics and origin | Tests |
|---|---|---:|
| `test_validation.py` | Input validation (SOC codes, area codes, series construction, `igce_wage_benchmark` `occ_code` normalization) + 2026-12-14 silent-error audit regressions (S1–S5, S7, P1–P4; formerly `test_audit_fixes.py`) | 88 |
| `test_wages_and_benchmarks.py` | Full tool sweep across states, metros, occupations, datatypes, industries, year guard, hourly/annual cross-foot regressions, and IGCE content fixes BLS-1–BLS-9 / hourly-only & annual-only measures (formerly `test_audit_r6.py`, `test_audit_r7.py`, `test_audit_r8.py`, `test_content_r9.py`, `test_content_e2e.py`, `test_content_round2.py`) | 197 |
| `test_snapshot.py` | Bundled release integrity: manifest and database hashes, provenance, golden values, footnotes, and the `source` block on every tool | 25 |
| `test_builder.py` | `scripts/build_oews_db.py` on synthetic BLS files: pivot, determinism, and schema-drift failures | 10 |
| `test_hosted_and_contract.py` | Hosted HTTP app (`/health`, guards, catalog), directory contract (annotations, no instructions, no key language), and installed CLI guidance (formerly `test_http.py`, `test_directory_contract.py`, `test_cli_guidance.py`) | 7 |
| `test_live_parity.py` | Bundled values vs the live BLS v1 API on a fixed 25-series sample (`BLS_LIVE_TESTS=1`, no key, one request; pinned by CI `data-refresh.yml`) | 1 |

- `scenarios/` holds standalone scenario scripts (not pytest; kept for
  reproducing early rounds).
