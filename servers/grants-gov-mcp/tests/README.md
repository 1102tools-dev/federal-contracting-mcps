# Test suite map

622 tests, all offline: 281 for the hosted Worker, 149 for the daily loader and
192 for the attachments job.
This server is hosted only, so its tests live beside the code they cover and
not in this folder. [../testing.md](../testing.md) explains how to run them.

| File | Topic | Tests |
|---|---|---|
| `deploy/grants-gov/test/tools.test.ts` | The tools over a small hand-made database: statuses, filters, sorts, paging, `get_grant`, summaries, argument checks, wording | 31 |
| `deploy/grants-gov/test/agencies.test.ts` | Agency matching over every code and name in Grants.gov's file, offices with no code, lists of agencies and words too general (round 1, items 1, 2 and 8; round 2, items 4, 9 and 10) | 14 |
| `deploy/grants-gov/test/answers.test.ts` | What answers say about their limits: passed forecasts, overlapping groups, dropped records, cut texts, contacts, attachments, an old file, offices found by name, and what the descriptions promise (round 1, items 7 to 10 and 13; round 2, items 4, 5 and 8 to 10) | 14 |
| `deploy/grants-gov/test/attachments.test.ts` | Attachments: the list, text in parts, names and positions, `search_attachments` ranking and snippets, shared files, missing or unreadable attachments, versions of an announcement, expired agency pages, and the same answers from either place they are read | 38 |
| `deploy/grants-gov/test/attachments-copy.test.ts` | Attachment search while the origin server cannot answer: the same answers from both databases, the states in which it is refused, limits | 11 |
| `deploy/grants-gov/test/attachment-filters.test.ts` | Attachment search by applicant type, dates and award ceiling, and the maximum ceiling in all three search tools | 8 |
| `deploy/grants-gov/test/exact.test.ts` | Exact text in attachments: phrases over a page break, symbols, short codes, numbers with commas, names in capitals, the reader's own notes, files with the same text | 17 |
| `deploy/grants-gov/test/inside.test.ts` | Several words in one opportunity's attachments: passages, places, words not found, refusals, speed | 13 |
| `deploy/grants-gov/test/later-parts.test.ts` | Later parts of a long attachment: what they carry and what they leave out | 8 |
| `deploy/grants-gov/test/keywords.test.ts` | What keywords match: plurals, words for one subject, compound spellings, slashed terms and numerals, filler words and questions, pasted titles, symbols and odd input, request wordings, form and section numbers, on both kinds of index (round 1, items 3 to 6; round 2, items 1 to 3, 6, 7 and 9; rounds 3 and 4) | 52 |
| `deploy/grants-gov/test/origin.test.ts` | Production: which side answers, `/health`, the exact limits, the daily swap, and cached answers at midnight (round 1, item 12) | 24 |
| `deploy/grants-gov/test/outcomes.test.ts` | What the call log keeps: every note has a code, filters by name only, a rough count, attachment reads, and nothing typed or answered | 8 |
| `deploy/grants-gov/test/round4b.test.ts` | First outside test: dashes and symbols in keywords, forecasts in close-date windows, placeholder ceilings, and summary values taken back by search | 14 |
| `deploy/grants-gov/test/round5.test.ts` | Second outside test: attachments that cannot be reached, placeholder amounts in filters, dropped symbols, date errors | 12 |
| `deploy/grants-gov/test/round6.test.ts` | Third outside test: words left out and counts by word in one opportunity, shared numbers, refused offsets, year limits | 8 |
| `deploy/grants-gov/test/worker.test.ts` | The HTTP edge: both protocol versions, health, limits, cached answers and public pages | 9 |
| `tests/test_grants_gov_loader.py` | The loader: reading, checking, storing and publishing the daily file, and its keyword index (round 1, items 3 and 11; round 2, item 11) | 149 |
| `tests/test_grants_gov_attachments.py` | The attachments job: new and changed files, the text of each file type, announcement versions, NIH and NSF pages, stopped and failed runs, and keeping the second search database in step | 192 |

- `tests/test_attachment_reader.py` covers the file reader this job shares with SAM.gov's.
- `deploy/grants-gov/test/fixture.ts` is the hand-made database, and `attachments-fixture.ts` its attachments.
- `deploy/grants-gov/test/agency-list.json` holds the agency codes and names of the file of 2026-12-29.
