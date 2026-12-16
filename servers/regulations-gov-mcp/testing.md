# Regulations.gov MCP: Testing

342 Python regression tests (`223` offline on every release, `119` live-gated with a key), plus `8` Cloudflare Worker tests in `deploy/regulations-gov/test/index.test.ts`.

## What is tested

All 9 tools, called through the MCP pipeline the way Claude or ChatGPT calls them (`mcp.call_tool`), not by calling the Python functions directly.

- **Input checks.** Empty or whitespace-only filters (an empty `agency_id` once returned all 1,951,938 documents), control characters, misspelled parameter names, reversed or malformed dates, path characters in IDs, unknown sort fields, a document ID where `comment_on_id` needs the hex object ID, and pages past the 40-page limit. Bad input gets a specific message saying how to fix it, including under MCP SDK 2.3.
- **Filters really filter.** Live tests confirm each filter the server sends changes the results, and that the API's real limits (40 pages, multi-agency and multi-field sorts) match what the server allows.
- **Open comment periods.** Soonest-closing documents come first, with the true total and a `truncated` flag.
- **Deadlines.** Deadlines are shown in Eastern time (Regulations.gov stores them in UTC, which reads a day late), labeled as Regulations.gov metadata, and linked to the notice and docket so you can confirm the controlling date.
- **Comments.** Counts are labeled as posted publicly, not received; organization lookups that fail leave the organization unknown; comment text comes back as plain text.
- **FAR case history.** Paged docket summaries with document counts by type, open-for-comment counts, and withdrawals labeled as withdrawals.
- **Keys and errors.** The API key is never shown in errors or logs; without a key, data tools return setup instructions; `get_access_status` reports key status without calling Regulations.gov.
- **Hosted service.** Compact results, publisher-key handling, tool catalog, request pacing, hourly budget and response cache.

Realistic rulemaking questions (open comment periods, comment deadlines and extensions, FAR case histories, posted comments) were also checked against Regulations.gov and the Federal Register before release. Those results are in the [October 10, 2026 release record](../../docs/releases/2026-10-10-content-audit.md).

## How to run the tests

From `servers/regulations-gov-mcp`:

```sh
uv run pytest                                                     # offline suite (no key needed)
REGULATIONS_LIVE_TESTS=1 REGULATIONS_GOV_API_KEY=your-key uv run pytest                # add live tests
REGULATIONS_LIVE_TESTS=1 REGULATIONS_GOV_API_KEY=your-key uv run pytest -m live_smoke  # small one-call-per-test live set
```

Live tests need a free [api.data.gov key](https://api.data.gov/signup/) and are paced automatically. See [tests/README.md](tests/README.md) for what each test file covers.

## Known limits

- **Key required locally.** api.data.gov keys allow 1,000 requests per hour. The server keeps itself to 950 per rolling hour (`API_DATA_GOV_HOURLY_CAP`), spaces requests 0.6 seconds apart, and honors `Retry-After` without automatic retries. `DEMO_KEY` allows only 10 requests per hour.
- **Filter values are case-sensitive.** `Proposed Rule`, `Rule`, `Notice`, `Rulemaking`, `Nonrulemaking`; lowercase values return 0 results with no error.
- **40-page limit.** Searches reach at most 40 pages (up to 4,000 records at 100 per page). Past that, results are flagged `truncated`; narrow by date (`posted_date_ge/le` for documents and comments, `last_modified_date_ge/le` for dockets).
- **Deadlines are provider metadata.** A Regulations.gov comment date can differ from the controlling date in the Federal Register notice (extensions, reopenings, conditional deadlines, or a different time zone). Check the linked notice's DATES section before relying on a deadline.
- **Posted comments are not all comments received.** Mass-mail duplicates and withheld submissions are not counted, and an organization label alone does not show an author's position.
- **Attachments are links only.** Attachment contents are not read, and some attachment links return HTTP 403.
- **Comment search rows have no organization.** Use `search_comments(include_organization=True)` (page size up to 25) to look each one up.
- **Read-only.** Posting comments and bulk downloads are out of scope.

## History

### 2026-12-16 9-MCP Worker Edge Polish (`2.0.12` / `24cfef5`)

- **Worker edge polish (`deploy/regulations-gov/src/index.ts`):** Enabled `GET || HEAD` on `publicDocs` (with `Cache-Control: no-store` on `/.well-known/openai-apps-challenge`), added `Allow: GET` on `/health` 405, and preserved `X-1102tools-Cache` alongside `X-1102tools-Backend` when `explainCapacity` rewrites responses.
- **Verification:** Offline Python **223 passed, 119 skipped, 0 failed**; Worker **8 passed, 0 failed** (`tsc --noEmit` green); deployed `regulations-gov-mcp` to Cloudflare and verified live (`HEAD /privacy` 200, `POST /health` 405 `Allow: GET`, `GET /health` 200, 9/9 tools).

### 2026-12-15 8-MCP Read-Only P0/P1 Sweep (`2.0.12`)

- Audited `deploy/regulations-gov/src/` and `servers/regulations-gov-mcp/src/` (L1 error/degraded cache bypass, key stripping/redaction, 950/hr Durable Object budget, input guards) and probed all 9 hosted tools live (including `get_access_status` uncached 0-cost, `far_case_history`, and strict boolean validation).
- **Result:** **0 P0 / 0 P1 confirmed** (`check_hosted_health.py regulations-gov` ok, Origin ok).

- **2026-12-14 Round 2 P0–P2 Audit Maintenance (`2.0.12`):** Added Worker-layer hourly budget coordination (`deploy/regulations-gov/src/hourly-budget.ts`), hardened `http.py`, `server.py`, and `deploy/regulations-gov/src/index.ts`, and synced `_pacing.py` and `_admission.py`. Added Round 2 regression tests (now consolidated in `tests/test_audit_regressions.py`) and expanded Worker tests. Verified offline Python **223 passed, 119 skipped, 0 failed**, Worker **8 passed, 0 failed**, and `check_hosted_contract.py regulations-gov` (9/9 unchanged).

- **2026-12-14 Silent-Error Audit & Fixes (`2.0.11`):** Hardened HTTP 200 `null`/empty detail responses, `_flag_no_data` pagination boundaries, `_add_organizations` null-attribute handling and systemic error short-circuiting, `_compact_listing` empty-`meta` cleanup and boolean facets, `401`/`403`/`3xx` error handling, consistent empty-string validation, `<li>` text spacing, hosted `X-1102tools-Release` header and scoped logger suppression, and Cloudflare Worker header hygiene, rate-limiter ordering, `withEdgeCache` request forwarding, and catch-block telemetry. Added 20 offline Python regression tests (now consolidated in `tests/test_audit_regressions.py`) and 5 Worker tests (`deploy/regulations-gov/test/index.test.ts`).

Earlier audit rounds and fixes are in this file's git history and in [changelog.md](changelog.md).
