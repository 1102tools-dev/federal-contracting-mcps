# Test suite map

236 tests, all offline: 94 for the hosted Worker and 142 for the daily loader.
This server is hosted only, so its tests live beside the code they cover and
not in this folder. [../testing.md](../testing.md) explains how to run them.

| File | Topic | Tests |
|---|---|---|
| `deploy/grants-gov/test/tools.test.ts` | The four tools over a small hand-made database: statuses, filters, sorts, paging, `get_grant`, summaries, argument checks, wording | 29 |
| `deploy/grants-gov/test/agencies.test.ts` | Agency matching over every code and name in Grants.gov's file (round 1, items 1, 2 and 8) | 8 |
| `deploy/grants-gov/test/answers.test.ts` | What answers say about their limits: passed forecasts, overlapping groups, dropped records, cut texts, contacts, attachments, an old file (round 1, items 7 to 10 and 13) | 9 |
| `deploy/grants-gov/test/keywords.test.ts` | What keywords match: plurals, compound spellings, filler words, symbols and odd input, on both kinds of index (round 1, items 3 to 6) | 13 |
| `deploy/grants-gov/test/origin.test.ts` | Production: which side answers, `/health`, the exact limit, the daily swap, and cached answers at midnight (round 1, item 12) | 20 |
| `deploy/grants-gov/test/outcomes.test.ts` | What the call log keeps: every note has a code, filters by name only, a rough count, and nothing typed or answered | 7 |
| `deploy/grants-gov/test/worker.test.ts` | The HTTP edge: both protocol versions, health, limits, cached answers and public pages | 8 |
| `tests/test_grants_gov_loader.py` | The loader: reading, checking, storing and publishing the daily file, and its keyword index (round 1, items 3 and 11) | 142 |

- `deploy/grants-gov/test/fixture.ts` is the hand-made database.
- `deploy/grants-gov/test/agency-list.json` holds the agency codes and names of the file of 2026-12-29.
