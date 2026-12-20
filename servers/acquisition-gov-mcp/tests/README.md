# Acquisition.gov tests

401 collected tests (398 offline, 3 opt-in live-gated), organized into 10 topic-based modules. Offline tests use captured HTML, generated PDFs and mocked transports; they do not call government services.

| File | Topic and historical coverage | Tests | Live |
|---|---|---|---|
| `test_server.py` | Core 5-tool MCP pipeline, per-tool coverage, tool routing, and P3 stdio/HTTP smoke checks | 121 | offline |
| `test_inputs_and_errors.py` | Boundary validation, forgiving section/`max_characters` inputs, clear error messages, and section/heading navigation | 108 | offline |
| `test_fable_regressions.py` | Independent-review regressions: HTTP task/process ownership, timeouts & recovery, HTML bounds, source completeness, agency aliases, parser errors, and version pins | 56 | offline |
| `test_pdf_and_dates.py` | PDF extraction, font/encoding/revision handling, letterhead issuance & effective-date parsing (including saved DOE/HHS/NASA content-round PDFs) | 49 | offline |
| `test_audit_regressions.py` | 2026-12-14 silent-error & speed-optimization audit regressions (index/guidance fail-closed checks, PDF outlined-text/date edges, bounded gzip/zip-bomb caps, mixed-case acronyms, curl cooldown, TTL caching, Python 3.10 timeouts) | 25 | offline |
| `test_hardening_and_http.py` | Hosted HTTP transport, admission, and security/resource hardening | 15 | offline |
| `test_pdf_ocr.py` | Page-image OCR for PDFs without a usable text layer | 12 | offline |
| `test_concurrent_pacing.py` | Slow calls overlap while call starts stay spaced | 6 | offline |
| `test_plain_errors.py` | Plain-words errors (2026-12-19): argument problems, source failures, PDF warnings | 6 | offline |
| `test_live.py` | Opt-in serialized live official-source checks (`ACQUISITION_GOV_LIVE_TESTS=1`) | 3 | 3 live |

Run from the repository root:

```bash
FEDERAL_API_MIN_INTERVAL_SECONDS=0 ACQUISITION_GOV_LIVE_TESTS=0 uv run --project servers/acquisition-gov-mcp pytest -q servers/acquisition-gov-mcp/tests
```

*(If a moved checkout has a stale `.venv/bin/pytest` shebang, run `servers/acquisition-gov-mcp/.venv/bin/python -m pytest -q servers/acquisition-gov-mcp/tests` directly. `tests/conftest.py` clears the server's in-memory TTL caches automatically before and after each test via `clear_caches()`.)*

Select a priority with `-m p0`, `-m p1`, `-m p2` or `-m p3`. The 23 original tests remain unranked and are included in the full run. P3 uses the real MCP stdio client and HTTP application locally; mock transport replaces government access.

The opt-in live suite covers every tool and the actual cached-curl path. It is serialized; retain the three-second delay and do not run live tests in parallel.

```bash
ACQUISITION_GOV_LIVE_TESTS=1 FEDERAL_API_MIN_INTERVAL_SECONDS=3 ACQUISITION_GOV_EVIDENCE_PATH=/tmp/acquisition-gov-live.json uv run --project servers/acquisition-gov-mcp pytest -q -s servers/acquisition-gov-mcp/tests/test_live.py
```

The evidence option writes observations to the selected path and a separate `-curl.json` file for the second test.

```bash
uv run --project servers/acquisition-gov-mcp python scripts/check_hosted_contract.py acquisition-gov
uv build servers/acquisition-gov-mcp
```

See [the test record](../testing.md) for results, resource-limit differences between platforms and the limits of sampled live coverage. Captured source text is test data, not a policy determination.

## Reproduce the direct-tool inventory

From the repository root, this collects test IDs without executing tests or calling upstream services:

```bash
PYTHONPATH=servers/acquisition-gov-mcp/tests COVERAGE_INVENTORY_PATH=/tmp/acquisition-gov-test-inventory.json uv run --project servers/acquisition-gov-mcp pytest -p inventory --collect-only -q servers/acquisition-gov-mcp/tests
```

The inventory uses collected parameter values and direct tool references in each test's source. Catalog-only and helper-only tests are separate. Review the recorded IDs when adding tests that invoke tools indirectly through a new helper.

## Broader hosted live check

Run only when the service is available and no other live run is active. The probe performs 24 sequential calls with a three-second pause, including PDFs from five agencies; it is not a load test.

```bash
python3 servers/acquisition-gov-mcp/tests/live_hosted_probe.py --output /tmp/acquisition-hosted-live.json
```

Add `--expected-sha COMMIT_SHA` to require a particular deployed release. The output records source hashes, timestamps, extraction states and timing; the test stops and preserves its observations on a failure. Review changed upstream source content instead of treating captured hashes as permanent expectations.

As of December 16, 2026 (v1.0.19), the offline suites pass **374 package tests** (with 3 opt-in live tests skipped), **91 root loader/sync/push/OCR-guard tests** (`tests/test_acquisition_gov_*.py`, all 8 files run in CI), **30 hosted Worker tests** (`deploy/acquisition-gov`), and **179 fixture parity cases** (169 identical, 10 documented differences, 0 unexpected differences). See [testing.md](../testing.md) and the root [TESTING.md](../../../TESTING.md).
