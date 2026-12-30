# Test suite map

282 tests, all offline: 133 for the hosted Worker and 149 for the daily loader.
This server is hosted only, so its tests live beside the code they cover and
not in this folder. [../testing.md](../testing.md) explains how to run them.

| File | Topic | Tests |
|---|---|---|
| `deploy/grants-gov/test/tools.test.ts` | The tools over a small hand-made database: statuses, filters, sorts, paging, `get_grant`, summaries, argument checks, wording | 29 |
| `deploy/grants-gov/test/agencies.test.ts` | Agency matching over every code and name in Grants.gov's file, offices with no code, lists of agencies and words too general (round 1, items 1, 2 and 8; round 2, items 4, 9 and 10) | 14 |
| `deploy/grants-gov/test/answers.test.ts` | What answers say about their limits: passed forecasts, overlapping groups, dropped records, cut texts, contacts, attachments, an old file, offices found by name, and what the descriptions promise (round 1, items 7 to 10 and 13; round 2, items 4, 5 and 8 to 10) | 14 |
| `deploy/grants-gov/test/attachments.test.ts` | Attachments: the list, text in parts, names and positions, `search_attachments` ranking and snippets, shared files, missing or unreadable attachments, and the same answers from either place they are read | 19 |
| `deploy/grants-gov/test/keywords.test.ts` | What keywords match: plurals, words for one subject, compound spellings, slashed terms and numerals, filler words and questions, pasted titles, symbols and odd input, on both kinds of index (round 1, items 3 to 6; round 2, items 1 to 3, 6, 7 and 9) | 21 |
| `deploy/grants-gov/test/origin.test.ts` | Production: which side answers, `/health`, the exact limit, the daily swap, and cached answers at midnight (round 1, item 12) | 20 |
| `deploy/grants-gov/test/outcomes.test.ts` | What the call log keeps: every note has a code, filters by name only, a rough count, and nothing typed or answered | 7 |
| `deploy/grants-gov/test/worker.test.ts` | The HTTP edge: both protocol versions, health, limits, cached answers and public pages | 9 |
| `tests/test_grants_gov_loader.py` | The loader: reading, checking, storing and publishing the daily file, and its keyword index (round 1, items 3 and 11; round 2, item 11) | 149 |

- `deploy/grants-gov/test/fixture.ts` is the hand-made database, and `attachments-fixture.ts` its attachments.
- `deploy/grants-gov/test/agency-list.json` holds the agency codes and names of the file of 2026-12-29.
