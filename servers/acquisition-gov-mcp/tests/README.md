# Acquisition.gov tests

Run from the repository root. Offline tests use captured HTML, generated PDFs and mocked transports. They do not call government services.

```bash
FEDERAL_API_MIN_INTERVAL_SECONDS=0 ACQUISITION_GOV_LIVE_TESTS=0 uv run --project servers/acquisition-gov-mcp pytest -q servers/acquisition-gov-mcp/tests
```

*(If a moved checkout has a stale `.venv/bin/pytest` shebang, run `servers/acquisition-gov-mcp/.venv/bin/python -m pytest -q servers/acquisition-gov-mcp/tests` directly. `tests/conftest.py` clears the server's in-memory TTL caches automatically before and after each test via `clear_caches()`.)*

Select a priority with `-m p0`, `-m p1`, `-m p2` or `-m p3`. The 23 original tests remain unranked and are included in the full run. P3 uses the real MCP stdio client and HTTP application locally; mock transport replaces government access.

The new live suite covers every tool and the actual cached-curl path. It is opt-in and serialized. Retain the three-second delay; do not run live tests in parallel.

```bash
ACQUISITION_GOV_LIVE_TESTS=1 FEDERAL_API_MIN_INTERVAL_SECONDS=3 ACQUISITION_GOV_EVIDENCE_PATH=/tmp/acquisition-gov-live.json uv run --project servers/acquisition-gov-mcp pytest -q -s servers/acquisition-gov-mcp/tests/test_live_hardening.py
```

The evidence option writes observations to the selected path and a separate `-curl.json` file for the second test. The older `test_live.py` is also opt-in; it is unnecessary to repeat it when the broader live suite has already covered its sources.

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

## Independent-review and audit regressions

- `test_fable_regressions.py` adds 55 cases for actual HTTP task/process ownership, simultaneous timeouts and recovery, HTML process bounds and responsiveness, source text completeness, agency aliases, parser errors, and installation-version pins. Test body receivers model a connected ASGI client rather than repeating the initial upload indefinitely.
- `test_audit_r12.py` adds 23 cases from the December 14, 2026 silent-error and speed optimization audit covering index/guidance fail-closed checks, PDF outlined-text and date edge cases, compressed error handling, bounded gzip decompression and zip-bomb caps, mixed-case agency acronyms, curl fallback cooldown, in-memory TTL caching, and Python 3.10 HTTP timeout compatibility.

As of December 14, 2026 (v1.0.17+), the offline suites pass **372 package tests** (with 3 opt-in live tests skipped), **91 root loader/sync/push/OCR-guard tests** (`tests/test_acquisition_gov_*.py`, all 8 files run in CI), **28 hosted Worker tests** (`deploy/acquisition-gov`), and **179 fixture parity cases** (169 identical, 10 documented differences, 0 unexpected differences). See [testing.md](../testing.md) and [deploy/acquisition-gov/testing.md](../../../deploy/acquisition-gov/testing.md).
