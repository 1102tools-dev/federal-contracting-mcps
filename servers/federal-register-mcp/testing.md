# Federal Register MCP: Testing

334 Python regression tests (229 run offline on every release, 105 call the live Federal Register API when enabled) plus 8 Cloudflare Worker tests in `deploy/federal-register/test/index.test.ts`.

## What is tested

All 8 tools, called through the MCP pipeline the way Claude or ChatGPT calls them (`mcp.call_tool`), not by calling the Python functions directly. That matters: an early `list_agencies` crash only showed up through the pipeline.

- **Input checks.** Document numbers (including pre-2011 forms such as `E9-12940`), `YYYY-MM-DD` dates, reversed date ranges, empty or whitespace-only filters, overlong terms, and page limits. Bad input gets a specific message saying how to fix it.
- **Right answers, not just valid ones.** Live tests compare tool output with direct Federal Register API calls: search filters (agency, type, docket, RIN, CFR title/part), document and batch lookups, facet counts, public inspection, open comment periods, and FAR/DFARS case history.
- **Open comment periods.** Results are sorted by deadline, and each answer says whether every matching document was scanned (`complete`) or the list was shortened (`truncated`).
- **FAR case history.** Combines docket and quoted-text matches and labels where each match came from.
- **Shape and size.** Large responses are trimmed by default; HTML error pages are never passed through.
- **Hosted service.** Tool catalog, request guards, response cache timing, and shared request pacing.

Realistic contracting questions (FAR Council co-filings, comment deadlines, case histories, agency queues) were also checked against the official API before release. Those results are in the [October 10, 2026 release record](../../docs/releases/2026-10-10-content-audit.md).

## How to run the tests

From `servers/federal-register-mcp`:

```sh
uv run pytest                                  # offline suite
FR_LIVE_TESTS=1 uv run pytest                  # add live tests (no API key needed)
FR_LIVE_TESTS=1 uv run pytest -m live_smoke    # small one-call-per-test live set
```

Live tests are paced automatically. See [tests/README.md](tests/README.md) for what each test file covers.

## Known limits

- **Archive starts in 1994.** Earlier publication filters are rejected. Older issues are in [GovInfo's digitized archive](https://www.govinfo.gov/features/digitized-federal-register-final).
- **Open-comment scan.** `open_comment_periods` scans up to 500 documents. When `complete` is false, an unscanned document could close sooner; narrow by agency or keyword, or use `search_documents` with `comment_date_gte`/`comment_date_lte`.
- **Indexed deadlines can lag.** A reopening notice can list a later deadline in its DATES section than the indexed close date. Check the document before relying on a deadline.
- **Page limit.** Pages above 50 are rejected because the API cannot reach them.
- **Rate limits.** The Federal Register does not publish numeric limits. The server paces its own requests and honors `Retry-After` without automatic retries.
- **Agency reorganizations.** Older documents can appear under an agency's former name; the server passes through the API's agency mapping.
- **Public inspection changes during the day.** Results reflect the queue at the time of the call.
- **Dates are not legal conclusions.** Effective dates and comment deadlines come from the published documents; they do not establish whether a rule applies to a given contract.

## History

### 2026-12-16 All-9-MCP Polish Pass (`1.0.24`)

- **Worker HTTP edge polish (`deploy/federal-register/src/index.ts`):** Added `HEAD` support on `publicDocs` (`/privacy`, `/terms`, `/support`, `/.well-known/*` returning `200` with null body), added `Allow: GET` on `/health` HTTP 405, and preserved `X-1102tools-Cache` alongside `X-1102tools-Backend` when `explainCapacity` rewrites capacity responses.
- **Python MCP polish (`servers/federal-register-mcp/src/federal_register_mcp/server.py`):** Trimmed surrounding whitespace in `_validate_date()`, added `presidential_document_type` to `get_facet_counts` docstring and missing-filter error message, added a guidance `note` when `far_case_history` returns `truncated=True`, and added `_validate_no_control_chars` / `_clamp_str_len(maximum=200)` validation to `list_agencies(query=...)`.
- **Verification:** Added `test_polish_date_strip_facet_error_list_agencies_and_far_case_note` in `tests/test_validation.py` and Worker edge assertions in `deploy/federal-register/test/index.test.ts`. Offline Python: **229 passed, 105 skipped, 0 failed** (`334` total); Worker `deploy/federal-register` (`npm test` + `tsc --noEmit`): **8 passed, 0 failed**. Deployed Worker to production, rebuilt `origin-host` origin container (`24cfef5`), published `federal-register-mcp` `1.0.24` to PyPI / MCP Registry, and verified live `HEAD /privacy` (200), `POST /health` (405 `Allow: GET`), padded ISO dates, and `initialize`/`tools/list` (8 tools).

### 2026-12-15 8-MCP Read-Only P0/P1 Sweep (`1.0.23`)

- Audited `deploy/federal-register/src/` and `servers/federal-register-mcp/src/` (Eastern-date L1 cache keys, error/degraded cache bypass, path-traversal and filter guards) and probed all 8 hosted tools across 19 live MCP calls (string-bool coercion, batch partial errors, FAR case history, and invalid-input rejections).
- **Result:** **0 P0 / 0 P1 confirmed** (`check_hosted_health.py federal-register` ok, Origin ok).

### 2026-12-14 Round 2 P0–P2 Audit Maintenance (`1.0.23`)

- Added `tzdata` to `pyproject.toml` and both Dockerfiles, hardened `http.py`, `server.py`, and `deploy/federal-register/src/index.ts`, and synced `_pacing.py` and `_admission.py`.
- **Verification:** Added Round 2 audit regressions (now consolidated in `tests/test_audit_regressions.py`) and expanded `deploy/federal-register/test/index.test.ts`. Offline Python **228 passed, 105 skipped, 0 failed**; Worker **7 passed, 0 failed**; `check_hosted_contract.py federal-register` (8/8 unchanged).

### 2026-12-14 Silent-Error Audit & Fixes (1.0.22)

- Fixed short-acronym agency matching in `get_public_inspection` (exact/boundary match instead of raw substring), added warning `note` on `includes_sub_agencies: false` fallback, and aligned Worker L1 TTL to 600s.
- Switched 4xx/shape failures to `ToolError` subclasses (`UpstreamValidationError`, `GovernmentApiError`) with HTTP 400 guidance so hints survive `mcp>=2.3`.
- Added `X-1102tools-Release` ASGI header forwarding, Eastern-time (`America/New_York`) date rollover in `open_comment_periods` and Worker edge cache keys, expected JSON container enforcement, prior `_version` preservation in `_data_version()`, null JSON field normalization, `get_documents_batch` bare-dict guard, and input normalization/bounds checks.
- Mocked `_get` in offline `test_validation.py` tests and added 14 audit regression tests (now consolidated in `tests/test_audit_regressions.py`), 2 HTTP header tests, 1 HTTP 400 error test, and 5 Worker tests (`deploy/federal-register/test/index.test.ts`).

Earlier audit rounds and fixes are in this file's git history and in [changelog.md](changelog.md).
