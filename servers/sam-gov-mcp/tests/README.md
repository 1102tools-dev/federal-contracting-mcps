# Test suite map

1,223 tests (849 offline, 374 live) organized into 8 topic modules. Each module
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
| `test_concurrent_pacing.py` | Shared request pacing when several calls run at once | 5 | offline |
| **Total** | | **1,223** | **374 live** |

These totals cover this Python package only.

## Hosted edition

The keyless hosted edition has its own suites: 488 Worker tests in
`deploy/sam-gov/test`, and Python suites in the repository's `tests/` folder.

| Files in `deploy/sam-gov/test` | Topic | Tests |
|---|---|---:|
| `agency-whole-words.test.ts`, `archived-agency-exact.test.ts` | Agency text: whole words, archived names | 7 |
| `keyword-letter-digit.test.ts`, `keyword-solicitation-number.test.ts`, `keyword-spelling-variants.test.ts`, `notice-spellings.test.ts` | Keyword spellings and solicitation numbers | 27 |
| `attachment-search.test.ts`, `search-attachments.test.ts` | `search_attachments`, in one notice and across notices | 72 |
| `attachment-notes.test.ts`, `attachment-queue.test.ts`, `attachments.test.ts` | Attachment text, its notes and coverage | 38 |
| `archive-window-notes.test.ts`, `time-zones-and-codes.test.ts`, `silent-error-audit.test.ts`, `outside-test-round1.test.ts`, `claude-followup.test.ts` | Notes, time zones, codes and filters from earlier audits | 37 |
| `entity-origin.test.ts`, `entity-origin-sql.test.ts`, `entity-origin-trips.test.ts`, `entity-tools.test.ts`, `batch.test.ts`, `name-matching.test.ts`, `name-index.test.ts` | Entity search, batches and name matching | 75 |
| `exclusion-origin.test.ts`, `exclusion-tools.test.ts` | Exclusion search | 26 |
| `word-diff.test.ts` | Change history | 6 |
| `explorer-fixes.test.ts`, `alerts.test.ts` | Explorer and email alerts | 92 |
| `answer-cache.test.ts`, `box-first.test.ts`, `origin-outage.test.ts`, `remote-sqlite.test.ts` | Cached answers and where data is read | 38 |
| `tools.test.ts` | Tool handlers and the MCP edge | 70 |

| Files in `tests/` | Topic | Tests |
|---|---|---:|
| `test_attachment_reader.py` | The file reader shared with Grants.gov: every file type, limits and failed reads | 106 |
| `test_sam_attachments_index.py` | The attachment search index: building, updating, symbols, numbers and ranking | 41 |
| `test_sam_attachments_queue.py`, `test_sam_attachments_sync.py` | The attachments job: queue order, throttling, undo, and the text of each file | 56 |
| `test_sam_attachments_reread.py`, `test_sam_attachments_retouch.py` | Stored text read again or corrected in place, and when the older text stays | 79 |
| `test_sam_across_notices_origin.py` | Attachment searches through the real query code | 12 |
| `test_sam_entit*.py`, `test_sam_exclusion_extract.py`, `test_sam_history_sync.py`, `test_sam_loader.py`, `test_sam_name_index.py`, `test_sam_public_*.py` and the other `test_sam_*.py` | Data loads, their checks, and the hosted release | |

## Live tests and scripts (Python package)

Live tests need `SAM_LIVE_TESTS=1` plus `SAM_API_KEY`, are paced 2-4 s apart
by `conftest.py`, and the small anchor set runs via `pytest -m live_smoke`.
Know your key's daily quota before a full live pass.

- `scenarios/` holds standalone scenario scripts (not pytest; retained for
  reproducibility of early rounds).
- `live_audit/` holds the paced live-probe harness behind round 10; it spends
  real quota and is documented in its own README.
