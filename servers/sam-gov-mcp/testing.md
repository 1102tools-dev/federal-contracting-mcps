# SAM.gov MCP: Testing

1,223 regression tests for the local 20-tool Python package (849 offline on every release, 374 live-gated with your own key), plus **488 Cloudflare Worker tests** (`deploy/sam-gov/test/*.test.ts`) and **282 tests for the attachment reader and job** (`tests/test_attachment_reader.py`, `tests/test_sam_attachments_*.py`).

## What is tested

- **Local 20-tool package (`servers/sam-gov-mcp/`):** All 20 tools called through the MCP pipeline (`mcp.call_tool`), covering input checks (UEI, CAGE, NAICS, PSC, set-aside, business/SBA codes, date formats and spans, page limits), SAM.gov API quirks (`exclusionName`, `offset` page indexing, 400,000-record Contract Awards ceiling, HTTP 200 error bodies), reps & certs, SBA certification exit dates, credential redaction, and shared pacing.
- **Hosted 7-tool Worker & Explorer (`deploy/sam-gov/`):** Opportunity search and summaries, the 6-year archive, attachment text and search inside attachments, entity and exclusion search (close-name suggestions, SBA lapsed status, 1,000-record cap), answer caching, and nightly email alerts.

Earlier October 2026 content audit results are in the [October 10, 2026 release record](../../docs/releases/2026-10-10-content-audit.md).

## How to run the tests

Local Python package (from `servers/sam-gov-mcp`):

```sh
uv run pytest                                                        # offline suite, no key needed (849 tests)
SAM_LIVE_TESTS=1 SAM_API_KEY=your-key uv run pytest                  # add live tests (374 tests)
SAM_LIVE_TESTS=1 SAM_API_KEY=your-key uv run pytest -m live_smoke    # small live anchor set (~10 calls)
```

Hosted Worker (from `deploy/sam-gov`):

```sh
npm run check                  # wrangler types + tsc --noEmit
npm test                       # offline Worker tests
npm run contract               # verify tools-contract.json parity
```

Attachment reader and job (from the repo root):

```sh
uv run --no-project --python 3.12 --with pytest --with pymupdf --with python-docx --with openpyxl --with olefile --with xlrd --with httpx --with starlette pytest -q tests/test_attachment_reader.py tests/test_sam_attachments_*.py
```

Live Python tests are paced 2–4 seconds apart; a personal key with no SAM role gets about 10 requests a day, so a full live pass needs a federal or system-account key. See [tests/README.md](tests/README.md) and [tests/live_audit/README.md](tests/live_audit/README.md) for local suite details.

## Known limits

- **Local key limits:** From 10 requests a day (non-federal, no SAM role) to 10,000 a day (federal system account). Keys expire every 90 days.
- **Public REST APIs only (local):** OASIS+ and login-required transactional endpoints are not covered. Contract Awards paging stops at 400,000 records; history reaches back to FY1970 (volumes thin before 1980).
- **Hosted edition coverage:** Active SAM.gov notices, a rolling 6-year archived history, 90 days of active public attachments (PDF, DOCX, XLSX, ZIP with OCR), and 6 years of tracked field, description, and version-to-version Silent Edits. External-portal attachments (such as PIEE/NECO/DIBBS) and Login.gov/CUI-restricted files are not included.
- **Attachment text:** Checked boxes on scanned or flattened forms are not read, and OCR can misread figures; confirm both in the original file. Across notices a search word finds only itself, not its plural, and words that are never on one page leave a notice out, with a count.
- **Entities and exclusions:** Hosted entity data is updated daily (through the previous US Eastern day). Public-display opt-outs are absent from SAM.gov's public files, so zero matches never proves an entity is unregistered or cleared. Active registration does not prove current SBA certification; check `certificationExitDate`.
- **Source data gaps:** Notices can have blank descriptions, missing work locations, or deadlines without time zones. Estimated and award amounts in notices are not verified obligations; use USAspending for obligation totals.

## History

### 2026-12-31 Agency Words, Deadlines and Shared Numbers (#696, #701, #704)

- **Agency text matches whole words:** `Labor` returned laboratories and `State` the United States Government Publishing Office. Plurals, shortened words and joined abbreviations (`SOCOM` in USSOCOM) still match.

| Agency text (latest versions, all dates) | Before | After |
|---|---|---|
| Labor | 56 | 8 |
| State | 452 | 402 |
| Engineer | 36 | 28 |
| ANG | 212 | 150 |
| VA, GSA, DHS, DOL, HHS, NIH, FAA, USDA, Army, ICE, NAVSEA, U.S. Coast Guard, Navy, Air Force, NAVFAC, USACE | same | same |

- **Deadlines before the posted date:** `deadline_to` alone returned such notices (solicitations due by 2027-01-15: 1,391, now 1,213, the same as with `deadline_from`). Most are cancellations or updates posted after closing, so they are now left out by default like any other past deadline, in search, counts and attachment search. A newly posted notice whose deadline would fall in the near future with one year added is kept, as a mistyped year.
- **Shared solicitation numbers:** some offices post a later notice under the same number with an ending such as `_1`, and `get_opportunity` opened the earlier one. It now opens the newest current notice and names the others. A number typed with its ending opens exactly that notice.

Tests: 15 new (`agency-whole-words.test.ts` 4, `alerts.test.ts` 1, `notice-spellings.test.ts` 7, `search-attachments.test.ts` 1, `tools.test.ts` 2). Worker suite 488 passed.

### 2026-12-31 Attachment Search Fixes (#691 to #694, #697 to #699)

| What was wrong | Now |
|---|---|
| `36C24E27R0001` searched only a special notice with no files, though the justification under the same number has two files with the phrase (#691) | The latest version of every notice under the number is searched |
| `36C25926Q0880`: of two versions posted in the same second, the one labeled latest has no attachments and the other has all nine, so `arresters` was found nowhere (#693) | Both are searched by number; by notice ID, a note names the other. 96 active numbers had such a pair in the file of 2026-12-29, and for 9 only the other version has text |
| Words only the reader wrote, such as the line on top of a scanned page, matched hundreds of notices (#692) | They are not searched |
| `C++` and `C#` were searched as the letter c, `.NET` as net, `50%` as 50 (#694) | Symbols that touch a word must be in the text |
| Places after an unreadable page were off (#697) | Right in all 146 files affected: of 3,479 places sampled, 3,273 land on their word and 206 on the note of a page that is not shown |
| `DOE` matched "does"; `OR` across notices was dropped without a note; files too long to be read whole were not named when a word was not found (#697) | Fixed, and each is said |
| "speciﬁcations", "CO₂", phrases over a page break and words split at a line end were missed; `subcontract*` and `certif*` timed out across notices (#698) | Found; 318 and 403 ms |
| `8(a)` and `A-10` matched without their punctuation (#698) | `"8(a)"` 1,626 notices, now 1,448; `"A-10"` 651, now 57 |
| `675,008.12` was found in 2,675,008.12, and `250` in $250,000 (#698, #699) | `250` 1,163 notices, now 997; `000` 2,212, now 890; `2026` the same |

- **Ranking:** with #698, of 87 test questions 73 keep the same first ten notices, 13 change one and 1 changes three.
- **Separate check:** for 16 numbers and phrases, a separately written check of about 47,600 real pages agreed with the index every time.
- **Speed:** 33 of 34 searches timed for #699 are no more than 5% slower than before; the other finds 91 more notices.
- **A test that depended on the date:** two older tests began to fail on 2026-12-31 because their notices' archive date was that day. The date is moved.

Tests: 71 new, 32 for the Worker (`search-attachments.test.ts`, `attachment-search.test.ts`) and 39 for the index and the query code (`test_sam_attachments_index.py`, `test_sam_across_notices_origin.py`).

### 2026-12-31 RTF Text, Reading Notes and an Index Alarm (#679, #695, #703)

- **RTF shown as codes:** four attachments stored on December 14, before RTF could be read, showed the file's own codes ("Is this requirem}{\rtlch\fcs1 ..."). The re-read kept them, because the new text "lacks 1512 of 1760 words" of the old. Raw codes no longer count as wording.

| File | Stored codes (characters) | Text |
|---|---|---|
| Vendor questions | 142,813 | 33,311 |
| Attachment 11 | 327,576 | 3,989 |
| SF 330 | 954,879 | 27,783 |
| GSA 527 | 371,491 | 4,207 |

- **RTF reader:** text boxes are read in their place, which adds missing field labels on the SF 330 and GSA 527, and an emoji or a two-byte code page no longer breaks the file.
- **Descriptions:** `get_opportunity` and `get_data_status` say that pages read by OCR are labeled and that checked boxes on scanned or flattened forms are not read.
- **Alarm:** the health check reports the attachment search index when it is more than 24 hours behind the job's last run with notices still to index, or is not being served.

Tests: 18 new (`test_attachment_reader.py` 12, `test_sam_attachments_reread.py` 4, `test_origin_copy_health.py` 2).

### 2026-12-30 Search Inside Attachments (#684, #686 to #690)

A new tool, `search_attachments`, searches inside one notice's attachments, or across those of every notice that passes the filters of `search_opportunities`.

- **One notice:** each word or quoted phrase is looked for separately, with its file, page, sheet or slide and the place to read on. Words found nowhere, and files that were not searched, are named.
- **Across notices:** one result per notice, best match first. Wording that many notices share weighs less, and notices that match only in a clause or file already listed come last, marked `repeat`. Notices whose words are never on one page are left out and counted.
- **When it cannot answer,** it says so, gives no count, and the answer is not cached.
- **Measured** on 11,430 notices and 54,228 files, on a desktop computer: 76 questions across notices took a median of 118 ms; 20 questions inside one notice, with up to 661 attachments, a median of 146 ms and at most 656 ms. Ordinary notice searches kept their speed beside attachment searches running without a pause.
- **Found right after launch (#689):** a search with archived notices among its results returned an error. A test now sends 33 searches through the real query code.

Tests: 53 new, 39 for the Worker (`attachment-search.test.ts` 20, `search-attachments.test.ts` 19) and 14 in Python. Worker suite 441 passed.

### 2026-12-30 Stored Attachment Text Corrected and Read Again (#677, #680, #681, #682, #685)

- **Notes (#677):** an answer says how many pages were read from images, that a form's checkboxes are listed but not which are checked (SF 30, SF 1449, DD 254), and which rows and sheets of a long workbook were left out. On all 53,399 stored files, 6,639 get the first note, 6,237 the second and 252 the third. 31 more pages of coded letters ("5HPRYH" for "Remove") are hidden. All other text is identical.
- **Corrections without a download (#680):** joined letters (1,612 files), symbol-font bullets and boxes (1,961), words split at a line end (818), labels on fully scanned files (2,466) and other faults, 6,725 files in all. A second pass changes nothing, and undoing it restores every text byte for byte.
- **Word and Excel (#681) and PDF (#685) files read again:** 12,318 Word, Excel and RTF files, then 4,899 distinct PDFs that are amendments or have gaps, are queued for the new reader, newest posted first. The PDF pass finished with all 4,901 distinct files read; 15 kept their older text and 55 could no longer be downloaded. The older text stays when the new reading fails, is empty, or lacks a sheet or more than 2% of the older words.
- **Lost sheets (#682):** in the first 2,833 files, 3 long workbooks lost whole sheets because the first one filled the length limit. Sheets now share the limit, and the three were repaired from the files kept (now 10, 10 and 16 sheets).
- **Checked on 409 real PDFs:** the 259 without scanned pages lost no wording except an "Adobe Reader" message, and the 150 with them differ by under 0.5% of the words in every file.

Tests: 95 new, 17 for the Worker (`attachment-notes.test.ts`) and 78 in Python.

### 2026-12-30 One Attachment Reader and Job Limits (#676, #678)

- **The reader:** one module for SAM.gov and Grants.gov. For SAM.gov it reads Word text boxes, nested tables and tracked insertions in their places, keeps blank Excel cells so that values stay under their headings, shows live PDF checkboxes, and reads pages of coded letters by OCR. Each file is read under a time and memory limit, and a failed reading is never shown as complete.
- **The job:** replaced text is kept for 30 days and can be put back, unfinished notices go before re-reads, and repeated throttling pauses only the re-reads.
- **Checked:** a trial on 1,182 public attachments found four reader bugs, all fixed.

Tests: 107 new, 91 for the reader and 16 for the job's queue.

### 2026-12-30 Outside Test: Keyword Exclusion and Undashed Numbers (#675)

- **Minus and NOT:** `cybersecurity -hardware` gave 2,765 notices, the same as `cybersecurity hardware`. The word is now left out (6,208 of 8,973), in search and counts alike. A dash inside a term (`52.212-2`, `follow-on`) is still part of it.
- **Numbers without dashes:** `get_opportunity` did not find `W912CN27QA011`, filed as `W912CN-27-Q-A011`. It does now.
- **Notes:** active-only answers say how many matching notices are past their archive date; `search_entities` says in its notes when a count stopped at 1,000; an exclusion that differs only by a company suffix is described as that.
- **Checked:** of 573 other calls on the same data, 378 are identical, 193 differ only by the archive-date note and 2 only by the 1,000 note.

Tests: 6 new (`outside-test-round1.test.ts`), covering every item, which fail on the old code. Worker suite 385 passed.

### 2026-12-26 Change History Shows Only the Changed Words

- **Unrequested content check:** 12 ordinary customer questions through two AI models (475 calls): 0 archived notices in 146 searches that did not ask for the archive, 0 attachment text in 64 lookups that did not ask for a file.
- **Change history:** most descriptions are one long line, so `get_opportunity` returned the whole old and new text for a one-word edit, and long ones were cut off before the change. Each edit now shows `[-removed-] {+added+}` with a few words around it. An edit cut off when it was stored is completed from the current description or a neighboring change; if neither fits, it says so. SAM Explorer's notice view shows the same, removed words in red and added words in green (checked in a browser at desktop and phone widths).
- **Real notices:** 204 description edits on 124 notices: answers half as long, history 80% shorter. The 187 complete edits match an independent word count (0 mismatches); 16 of the 17 cut-off edits now show their change.

Tests: `test/word-diff.test.ts` (6 tests, one over 300 random edits). Worker suite 374 passed; type check clean.

### 2026-12-21 Exclusion Name Search (Wave 4a)

- **Counting rule (owner's decision):** `totalRecords` for a name search now counts what SAM.gov's exclusion name search counts: records whose own name holds every word of the query as a whole word, in any order, with punctuation and hyphens as word breaks. Before, it also counted letters inside longer words and names run together, so "ZTE" counted 26 (SAM.gov 1), "DJI" 59 (1) and "Sberbank" 104 (93). On the full exclusions file the totals now equal SAM.gov's: Huawei 8, DJI 1, Sberbank 93, Richard Ayvazyan 1 (and "Ayvazyan Richard" 1), Rosoboronexport 4.
- **Other matches listed, counted apart:** records whose name matches only partly (`partialWordMatches`, `matchedOn: "partialWord"`, such as Djibril for DJI and "SBER BANK" for Sberbank) and records found only through their cross-reference ("also") names (`crossReferenceMatches`, `matchedOn: "crossReference"` with `matchedName`, such as Skycom Tech for Huawei) come after the direct matches (`matchedOn: "name"`). They are never added to `totalRecords`. `listedRecords` counts the whole list that `page` and `size` walk, and a note explains the counts. Before, cross-reference names were not searched at all. The 3 Proven Honour and Proven Glory records SAM.gov's free-text search returns for "Huawei" are linked by something not in the public file, so they still are not found.
- **"Last First" without a comma:** "Doe John" missed John Doe; only "Doe, John" was read as last name first. Words now count in any order, and a two-word name is also searched swapped among partial and cross-reference matches.
- **Letters across word breaks:** a short name or acronym (up to 4 letters, or up to 6 typed in capitals) now matches only at the start of a word. "ZTE" no longer lists "HERNANDEZ TERRY", and "SMIC" no longer lists 94 names such as "KOSMICHESKIE".
- **Blank or swapped state:** `state_province` matches the file's state field exactly, as SAM.gov's own search does ("Huawei", CHN, "Guangdong" is 0 there too), and dropped records with a blank state or the province in the city field without saying so. With a name, UEI, CAGE or country, the answer now says how many such records were left out; a state written only in the city field no longer reads as "not used by any record".
- **Tests:** 6 Worker tests fail before and pass after (`exclusion-tools.test.ts`, including the counting rule and paging over the combined list). Worker suite 344 tests, 343 passed, 1 skipped; `npm run check` clean.

### 2026-12-21 Notice Keyword Spellings (Wave 4b)

Owner's decision: suggest other spellings, never widen a search silently.

- **Solicitation numbers without dashes:** "N0024425Q0004" found nothing filed as "N00244-25-Q-0004". A number read from keywords, `solicitation_number`, the Explorer and saved alerts now match it as written, without its dashes, and (for a PIID-shaped number) with the dashes SAM.gov shows. Ordinary keywords are unaffected.
- **"Department of War":** the Department of Defense's secondary name since 2025 matched no agency; it (and "Dept. of War", "War, Department of", "War Department") now reads as the Department of Defense.
- **Other-spelling suggestions:** a keyword search with fewer than 10 matches names other spellings from a short reviewed list (`deploy/sam-gov/src/keyword-variants.ts`, 21 entries): "cyber security"/"cybersecurity", "health care"/"healthcare", "A&E"/"architect-engineer", "O&M", "R&D", "defence"/"defense", "programme", "centre", "owner's representative" and others. Active-only searches give the other spelling's count with the same filters; over the archive the suggestion alone. Results and totals are unchanged, and "women's" is never widened to women-owned set-asides.
- **Aircraft-style designators:** "C-130" missed "C-130J" and "C-130H" (6-year archive: 1,612 latest notices, 2,038 with the variants; active 67 to 77), "F-35" missed "F-35A" (archive 1,011 to 1,048). A letter-dash-number designator (1-3 letters, 1-4 digits) now also matches it followed by one variant letter. "B52" and "B-52" matched "(b) 52.212-4"-style clause citations (archive 4,868 to 1,148; none of the 3,765 citation-only notices mentions the bomber or Stratofortress); those are left out. The Explorer read the number as a prefix, which took longer numbers ("C17" matched "U.S.C. 1792": 3,025 against 819; "F-35" took "F-350" trucks) and gave C17 and C-17 different totals; both now match the same notices.
- **Agency text no notice has:** it scanned every notice before answering zero; it is now answered at once from the current and archived agency name lists, with the closest-name note. An office found only in the archive is still searched, and a list that cannot be read means the search runs as before.
- **Regression check:** 25 unchanged searches (keywords, NAICS, set-asides, agencies, with and without the archive, search and summarize) give identical totals; archive counts compared before and after the change on the real archive.

Tests: `test/notice-spellings.test.ts` (12 tests; 9 fail before the fix, 3 guard unchanged behavior); round 14 and 15 designator checks updated for the variant letters. Worker suite 338 tests, 337 passed, 1 skipped; `npm run check` clean; tool contract updated.

### 2026-12-21 Entity and Exclusion Wording and Figures (Wave 3)

- **`get_data_status`** and the notes on entity answers misdescribed how often entity and exclusion data is refreshed; corrected, along with the `search_entities` description and `source`.
- **Wrong figures:** two size and time figures on the entities and exclusions entries were wrong; they are no longer shown.
- **Unreadable-record note:** it counted 4 records though 3 of them were available, and a search for one of those said it was missing. The note now counts only records that are really missing.

Tests: 5 new Worker tests, all failing before the fix. Worker suite 326 tests, 325 passed, 1 skipped; `npm run check` clean; SAM.gov Python suites 145 passed.

### 2026-12-21 Faster Entity and Exclusion Searches (Wave 2)

- **Speed:** `search_entities`, `search_exclusions` and `get_data_status` do less work per question, and no longer retry requests that cannot succeed. Answers are unchanged.
- **Missing warning:** when the list of unreadable records could not be checked, the warning was dropped and the answer was cached for an hour. Such an answer now says so, is marked `incomplete`, and is not cached.
- **Tests:** 11 new Worker tests, 10 fail before the change. Worker suite 322 tests, 321 passed, 1 skipped; `npm run check` clean.

### 2026-12-21 Entity and Exclusion Name Searches (1.3.49, 1.3.50)

- **Entity names:** `search_entities` name searches could answer from month-old data; they now use the current data. 39 entity questions checked (names exact, partial, lowercase, punctuated, DBA, misspelled, none; UEI and CAGE; NAICS at 2-6 digits; states; business and SBA codes; status, purpose, sections, pages).
- **"Last, First" exclusion names:** `search_exclusions` names written "Last, First" (for example "Doe, John") failed with "temporarily unavailable"; they now work.

### 2026-12-21 Entity Data Updated Daily

Hosted entity data could be up to a month behind; it is now updated daily. The tool contract is unchanged.

- **Renewal shown Inactive (XZ7NK4Z58W97):** a renewed registration now shows as Active the next day, with its new expiration date.
- **`registrationDate` (UFB4JBAB7365, MVQDHZ98DDW4):** gave the latest submission (2026-04-29, 2026-06-08), not the first registration (2019-05-14, 2017-04-25). Now the first registration.
- **Business type 27, HUBZone counts (WV 29 vs 31) and SBA certifications (HU6QZUXLELZ8):** some were missing; they are now included with entry and exit dates.
- **Exclusion flag N for a newer exclusion (EV5EP3N9F4X9):** SAM.gov's own entity record also says N. The flag is kept, and an entity with an active exclusion now gets an `exclusionStatusNote` plus a page note.
- **NAICS exception "E":** the round 10 fix applies.
- **Deleted notices:** not fixed. SAM.gov's Get Opportunities API accepts only `status=active`, so there is no cheap, reliable list of deleted notices. This stays a P3.
- **Tests:** Worker suite 298 passed, 1 skipped; `npm run check` clean.

### 2026-12-21 Attachments: Re-Reads and More File Types (owner-approved fixes)

- **Re-reads:** attachments whose text came out empty, unreadable or partly read are now read again, and long notices that stopped part-way (69f71547: 205 links, stopped near link 148) continue where they stopped while the notice is active.
- **File types:** `.doc` (Word 97-2003), `.xls`, `.pptx` and `.rtf` text is extracted; old PowerPoint (`.ppt`) stays labeled as not read. Files are read by their real type, so a `.docx`/`.xlsx` that is really an old-format file, a `.doc` that is RTF, or a name with a dot but no type ("Amendment No. 1") is read correctly.
- **Zip and portfolio members:** members that are a skipped type, oversized, empty, encrypted or unreadable, and damaged or oversized zips, are listed in `skipped` with the reason instead of dropped.
- **OCR labels:** the time-budget note counts pages OCR finished and names the pages not read; OCR that reads as drawing or image noise is marked `ok_ocr_noisy` with a note that the text is unreliable.
- **`get_data_status`** reports attachment freshness and coverage, and `get_opportunity` shows new attachment text as soon as it is available.
- **Tests:** attachment suites **73 passed**; Worker **296 passed, 1 skipped**; `npm run check` clean; tool contract unchanged.

### 2026-12-21 P2/P3 Fixes: Time Zones, State Codes and Filter Notes

These are P2/P3 fixes the owner asked for after sweep round 15. They change labels, date math and error messages only; answers are otherwise the same.

- **Revision-history times and `posted_at`:** a change between two versions of a notice stored the new version's posting time, which SAM.gov gives in US Eastern with no zone, with a "Z", so it read 5 hours early (47QTCB22R0001: "2026-10-16T14:40:29Z" for a 14:40 Eastern posting). `get_opportunity` now gives those times in true UTC; it recognizes them by matching the version's posting time, looking up versions beyond the 20 related notices listed. In-place edits already stored UTC and are unchanged. `posted_at` now carries its Eastern offset ("2026-11-20T15:17:27-05:00").
- **Zone-less deadlines:** SAM.gov's file gives some deadlines with no time zone (DARPA-SN-27-19, "2026-12-23T14:00:00"). Search results and `get_opportunity` now add `response_deadline_assumed_zone` (e.g. "US Eastern (-05:00)"), the zone the deadline is read in for sorting and filtering (the contracting office's local time, Eastern when unknown), with a note. The published deadline text is unchanged.
- **SBA certification `lapsed`:** compared the exit date with the UTC date, so for a few hours each evening a certification ending that day read as lapsed. It now uses the US Eastern date, as the registration expiration check does.
- **Made-up state codes:** `office_state`, `place_of_performance_state` and entity `state_code` answered "XX" with "no matches". A code that is not a US state, territory or military (AA, AE, AP) code and matches nothing now gets a clear error. Real US codes with no matches stay a normal no-match, and foreign codes in SAM.gov's data still answer (office state "DF" for Mexico City offices; entity provinces such as "ON").
- **Past-deadline note:** now says a notice whose deadline is before its posted date is kept like an undated notice if posted within the past year. Changed 2026-12-31: such a notice is now left out by default like any other past-deadline notice, unless it was posted in the past 60 days and its deadline would fall in the next 60 days a year later (the year is likely mistyped). With `deadline_to` set it is always left out.
- **Justification filter note:** `notice_types` "Justification" now says the older "Justification and Approval (J&A)" type (77 active notices, posted 2017-2019) is separate and how to include it, the reverse of the existing J&A note. Filters stay exact.
- **Tests:** `deploy/sam-gov/test/time-zones-and-codes.test.ts`, 8 tests, all failing before the fix. Worker suite 291 passed, 1 skipped; `npm run check` clean; tool contract unchanged.

### 2026-12-21 Sweep Round 15: Keyword Spelling Variants

- **Silent errors:** (1) Round 14's change also searched a bare one-letter, one-digit code as its split spelling, and the split phrase matches paragraph and clause numbering. "B2" answered 10,661 notices (Explorer and CSV export the same) against 678 for "B2" quoted; over the 6-year archive "B2" went from 1,047 notices to 16,945, almost all "(b)(2)" citations and "2.2. B" outlines. "E2" picked up "(e)(2)", "5G" "5.g." outlines and "5 g" quantities, "M4" "M.4". (2) A hyphenated word typed as a keyword is indexed as two words, so it missed the joined spelling: "sub-contractor" found 43 open notices against 795 for "subcontractor" (archive 6,826 against 129,443), "re-compete" 3 active against 49 for "recompete", "on-site" missed 10,351 archived "onsite" notices.
- **Checked and correct:** round 14 codes on real answers ("C130 engine" and "C-130 engine" both 339; multi-word keywords with codes; quoted phrases stay exact; leading-zero codes such as N00024 add almost nothing); plurals and word endings ("drone"/"drones", "modeling"/"modelling") already match through the stemmer.
- **Measured, not changed (no safe general rule):** abbreviations against full forms ("A&E"/"architect-engineer", "O&M"/"operations and maintenance", "R&D"), slashes ("HVAC/R", "QA/QC", small misses), British spellings ("defence" 520 against "defense" 232,997; mostly typed by few users and no rule that is safe for words like "hour" or "acre"), compound words typed as two words ("cyber security" 4,035 against "cybersecurity" 14,996), and possessives ("owner's representative" 132 against 1,469 without the apostrophe; dropping the "s" would make "women's" match every women-owned set-aside notice).
- **Fix:** no split that leaves a one-letter part next to a one-digit part; codes with a longer letter or number part (C130, F35, MQ9, COVID19, 96-100% the hyphenated code on the archive) keep both spellings, and a hyphenated short code ("B-2") still also matches the joined one. A hyphenated word whose parts are all letters, two or more each, also matches the joined word ("sub-contractor" also finds "subcontractor"). Quoted phrases stay exact. The MCP tools, the Explorer and saved alerts share the change.
- **Tests:** `test/keyword-spelling-variants.test.ts` (2 tests, both fail before the fix). Worker **283 passed, 1 skipped**.

### 2026-12-21 Sweep Round 14: Letter-Digit Codes in Keywords

- **Silent error:** keywords matched a letter-digit code only as typed. The keyword index splits words at punctuation only, so "C130" is one word and "C-130" is two ("c", "130"). "C130" answered 214 notices while "C-130" had 1,497 (7 vs 63 active), "F35" 3 vs "F-35" 8, and "COVID19" answered "No active notices matched" while "COVID-19" had 9; neither answer said the other spelling exists. Over the 6-year archive the two spellings together find "COVID19" 10,440 times against 451 as typed.
- **Checked and correct:** the round 13 solicitation-number reading of keywords on real answers (N6264927R0010 read as a solicitation number with its note; real keywords such as "541512", "8A" and "F35" not rerouted), the NONE note on every NONE filter, December notice counts by type against SAM.gov's own search (differences are SAM.gov double-posts that the latest-version view counts once, notices archived on SAM.gov today, and notices posted after the file was cut), exclusions and entity registrations against SAM.gov's API.
- **Fix:** a bare keyword that is a letter-digit code also matches its other spelling: split at its letter-digit breaks ("C130" also finds "C-130") or, for a hyphenated code whose every break is between a letter and a digit, joined up ("C-130" also finds "C130"). Quoted phrases stay exact. A split that would leave the word "a" or "i" on its own is not made ("8A" does not start matching "8 a.m."). The MCP tools, the Explorer and saved alerts share the change.
- **Tests:** `test/keyword-letter-digit.test.ts` (3 tests; 2 fail before the fix, the third guards the "8A" case); `test/explorer-fixes.test.ts` updated for the Explorer's prefix form. Worker **281 passed, 1 skipped**.

### 2026-12-21 Sweep Round 13: Solicitation Numbers as Keywords and NONE After May 2025

- **Silent errors:** (1) A solicitation number given as `keywords` answered "No active notices matched", because keywords search only titles and descriptions: N6264927R0010 (an open Navy solicitation) and N6247027C0001 (Ferrovial's $39.9M award notice, posted 2026-12-18) were both reported as not found, while the Explorer and saved alerts already read such a token as a solicitation number. (2) The round 12 note on set-aside code NONE was left off when `posted_from` was on or after 2025-05-31, but most notices with no set-aside still leave the code blank after that date: solicitations posted November 1 to December 20, 2026 were 7,601 blank (5,587 DLA, 1,110 Navy) against 822 NONE, so a NONE count for 2026 was about a tenth of the unrestricted solicitations with no word of the rest.
- **Checked and correct:** the round 12 notes on real answers (archive-start note present for 2020-06-01 to 2020-12-31 and absent for 2021-01-01 to 2021-03-31; retired notice types noted), search totals against summarize totals on the agency-text, multi-type and keyword archive paths, last-page counts when paging deep into archive results.
- **Fix:** when a single number-like keyword matches nothing, the same question is asked by solicitation number and those notices are returned with a note saying so; when that finds nothing either, a note says keywords do not search solicitation or award numbers and where to look. The NONE note now goes with every NONE filter and says most notices with no set-aside leave the code blank.
- **Tests:** `test/keyword-solicitation-number.test.ts` (3 tests, all fail before the fix); `test/archive-window-notes.test.ts` updated for the NONE note. Worker **278 passed, 1 skipped**.

### 2026-12-21 Sweep Round 12: Archive Window, NONE Set-Aside and Retired Notice Types

- **Silent errors:** (1) The archive keeps notices posted on or after its rolling start (2020-12-21 on this date). A posted-date range reaching back before it counted only the few notices still active, and the only note was the generic "archived window since 2020-12-21": `search_opportunities` posted 2020-06-01 to 2020-11-30 with `include_archived` answered 55 notices (SAM.gov's archive files hold tens of thousands), and `summarize_opportunities` FY2021 justifications by month read October 1, November 1, December 95 against 400-850 a month after. (2) SAM.gov's files began using the set-aside code NONE ("No Set aside used") on 2025-05-31; before that a notice with no set-aside leaves the code blank (186,439 archived notices posted in 2023 alone). NONE over FY2023-FY2025 counted 9,501 notices, all from June 2025 on. (3) "Justification and Approval (J&A)" is a type SAM.gov stopped posting in 2019: it found 77 active notices from 2017-2019 and none archived, while 33,507 archived justifications use "Justification". "Modification/Amendment/Cancel" is almost unused (2 active, none archived) because amendments and cancellations are posted as new versions that keep the original type, so cancellations over 2025 answered "No active or archived notices matched". (4) The `summarize_opportunities` description offered counts over "6 fiscal years"; the window starts 6 years before today, so its oldest fiscal year is only partly covered.
- **Checked and correct:** FY2023 archive against SAM.gov's FY2023 archive file (391,261 notices, every one present; counts by type match), FY2023 award notices (archive 70,285 latest plus 1,357 active = 71,642, matching SAM.gov's 1,359 active), DoD justifications by sub-tier for FY2024, sources sought by agency over the whole window, version history and related notices on 2021 and 2023 notices, and solicitation-number lookups preferring the solicitation over its award.
- **Fix:** a note when `posted_from` (or `posted_to` alone, or the months shown) reaches before the archive's start, saying those dates count only notices still active and to set `posted_from` on or after the start; a note on NONE unless `posted_from` is on or after 2025-05-31; a note on "Justification and Approval (J&A)" (without Justification) pointing to Justification, and on "Modification/Amendment/Cancel" explaining amendments and cancellations are new versions (use `include_earlier_versions`; cancellations usually titled "Cancelled"); the description now says the window starts 6 years before today.
- **Tests:** `test/archive-window-notes.test.ts` (4 tests, all fail before the fix). Worker **275 passed, 1 skipped**.

### 2026-12-21 Sweep Round 11: SBA Certifications Missing From the Monthly File

- **Silent error:** SAM.gov's monthly public entity file leaves out SBA certifications (8(a), HUBZone, WOSB, EDWOSB) for most registrations last updated March 18-30, 2026, though SAM.gov shows them. Active WOSB (A9) last updated on a day, file vs SAM.gov: 03-18 1 vs 70, 03-19 1 vs 84, 03-23 1 vs 57, 03-26 0 vs 44; 03-17 and 03-31 match. EDWOSB, HUBZone and 8(a) the same (03-18 to 03-20: 2 vs 55, 5 vs 51, 3 vs 29). About 500 certified firms, e.g. MT Coatings LLC (HU6QZUXLELZ8, SBA-certified WOSB since 2022) and Oceanetics (KZGBQ7W1GRC5, HUBZone). `search_entities` showed them with an empty `sbaBusinessTypeList` and left them out of SBA-code searches, which reads as "not certified". The gap is in SAM.gov's file.
- **Fix:** a registration last updated March 18-30, 2026 gets `sbaCertificationNote` saying SBA certifications may be missing from the file and to check SAM.gov or SBA, and the answer notes it; every SBA-code search notes that it can miss certified firms SAM.gov shows and that counts run lower than SAM.gov's.
- **Tests:** "registrations last updated March 18-30, 2026 warn that SAM.gov's file may leave out their SBA certifications" (fails before the fix). Worker **271 passed, 1 skipped**; SAM.gov Python suite **161 passed**.

### 2026-12-21 Sweep Round 10: NAICS Size-Standard Exceptions and Exclusion Name Order

- **Silent error:** the monthly entity file marks a NAICS code E when the code has size-standard exceptions (541330's military engineering, 541519's IT value-added reseller, 541715's aircraft standards); a separate exception string holds one Y/N per standard. E was read as small, so `search_entities` with assertions said `sbaSmallBusiness: "Y"` for firms SAM.gov rates not small under every standard: Booz Allen Hamilton (CAGE 17038) for 541330, 541519 and 541715; VWER, JV LLC for 562910 ("NN"); BG INS, LLC for 531120 and 531190 ("NN").
- **Fix:** the exception string is read: `sbaSmallBusiness` is the code's own standard (the first flag) and `sizeStandardExceptions` lists every standard's flag in SAM.gov's order; with no exception string the flag is left out, never assumed. Where the flag is not known, `sbaSmallBusinessNote` says so and to check SAM.gov.
- **Silent error:** `search_exclusions` listed name matches A to Z with no ranking, and names match on letters across word breaks, so "ZTE" and "ZTE Corporation" returned 26 records whose first page was "ENRIQUE ANTONIO HERNANDEZ TERRY", "EYVAZ TECHNIC" and similar; ZTE Corporation's active exclusion was on page 3, where a responsibility check reading the first page would miss it.
- **Fix:** a record whose name is the name searched comes first (company suffixes and "Last, First" handled as before), then names that start with it, then the rest A to Z. Totals and paging are unchanged.
- **Tests:** "a firm's own name comes first, ahead of names that only contain the letters" (Worker) and `test_naics_exception_flag_comes_from_the_exception_string_not_assumed_small`; all fail before the fix. Worker **270 passed, 1 skipped**; SAM.gov Python suite **161 passed**.

### 2026-12-21 Sweep Round 9: Agency Text That Matches No SAM.gov Name

- **Silent error:** agency text is matched against SAM.gov's department, sub-tier and office names, which SAM.gov abbreviates in many ways, so a name spelled differently matched nothing and the answer was a bare zero: "NAVSUP FLC Norfolk" said "No active notices matched", while SAM.gov writes the office "NAVSUP FLT LOG CTR NORFOLK" (126 active notices). No spelling list can cover every abbreviation.
- **Fix:** when `search_opportunities`, `summarize_opportunities` (active or with `include_archived`), or the Explorer search or overview find nothing, and the agency text (or any part of an Explorer agency list) matches no current department, sub-tier or office name, the answer notes the closest current names. Names are ranked by shared words, ignoring filler words ("of", "office", "department") and reading common abbreviations as the full words (FLC, FLT LOG CTR, CTR, CMD, DIST, ENDIST, HQ, NSWC, NAVAIR). The Explorer also returns them as `agency_suggestions`. If nothing comes close, the note says so and suggests a shorter part of the name, the acronym or the department. Agency text that does match a name, where other filters make the zero, gets no note.
- **Tests:** "agency text that matches no SAM.gov name gets the closest real names, never a bare zero" and "Explorer: agency text that matches no SAM.gov name returns the closest real names" (both fail before the fix). Worker **268 passed, 1 skipped**.

### 2026-12-21 Sweep Round 9: "Office, ST" Agency Text and "and" vs "&"

- **Silent error:** the Explorer reads a comma as a list of agencies unless the whole text is a name SAM.gov uses, so an office name with its state that is not SAM.gov's exact spelling was split, and the state code searched as an agency: "NAVSUP FLC Norfolk, VA" answered with every Veterans Affairs notice (2,216, since "VA" is Veterans Affairs) and none of the Norfolk office's, in Explorer search, overview, exports and saved alerts. `search_opportunities` found nothing for the same text.
- **Silent error:** agency text with "and" missed SAM.gov names written with "&": "Office of Construction and Facilities" matched none of "OFFICE OF CONSTRUCTION &  FACILITIES MGMT (36C10F)", "USA Engr R and D Ctr" none of "W2R2 USA ENGR R & D CTR" (about 23 offices use "&").
- **Fix:** a 2-letter U.S. state, territory or military code after a comma belongs to the name before it and is never an agency of its own (a leading "VA" is still Veterans Affairs); "office, ST" matches SAM.gov's own "OFFICE, ST" spelling, or the office text with a contracting office in that state (the change log, which stores no office state, matches the office text); "and" in agency text also matches "&" ("A and E" matches "A&E"), and "&" still matches "and".
- **Tests:** "Explorer: \"office, ST\" never reads the state code as an agency; \"and\" matches SAM.gov's \"&\"" and "agency text \"office, ST\" matches that office in that state; \"and\" matches SAM.gov's \"&\"" (both fail before the fix). Worker **266 passed, 1 skipped**.

### 2026-12-21 Sweep Round 9: "US EPA", "Army, Department of the", Vendor Names in Keywords

- **Silent error:** the round 8 fix matched agency text with a leading "U.S." dropped, so an acronym after the prefix was matched as text: "US EPA" matched every name containing "EPA" (every "DEPARTMENT"), 5,746 active and about 449,000 archived notices, mostly VA's and none of EPA's; "U.S. IRS" ("AFFAIRS") and "US ICE" ("SERVICES") did the same, in the MCP tools, the Explorer and saved alerts.
- **Silent error:** "Army, Department of the" and "Defense, Department of", written in the order SAM.gov uses for "VETERANS AFFAIRS, DEPARTMENT OF", matched nothing in `search_opportunities` and `summarize_opportunities`; the Explorer split them at the comma into "Army" or "Department of the" (13,145 active notices, half not Army's).
- **Silent error:** keywords match only titles and descriptions, so a vendor named only as an award notice's awardee was never found: keywords "Ferrovial" with notice type Award Notice and `include_archived` said "No active or archived notices matched", though Ferrovial won N6247027C0001 ($39.9M, award notice posted 2026-12-18).
- **Fix:** an acronym after "U.S." is looked up like the bare acronym ("US EPA" is EPA, "U.S. IRS" is the IRS), and a word of up to 3 letters left after the prefix is never matched on its own; "X, Department of [the]" is read as "Department of X" (SAM.gov's spelling where known) and is never split as a list; a keyword search of award notices or justifications, and any keyword search that finds nothing, notes that awardee names are not searched and points to USAspending.
- **Tests:** "\"US EPA\", \"U.S. IRS\" and SAM.gov's \"X, Department of\" order find only that agency's notices", "Explorer: \"US EPA\" and \"Army, Department of the\" find only that agency's notices" and "keyword search for a vendor's award notices says awardee names are not searched" (all fail before the fix). Worker **264 passed, 1 skipped**.

### 2026-12-21 Sweep Round 8: Natural Agency Spellings

- **Silent error:** after the round 7 fix for official department names, other natural spellings still matched part or none of an agency's notices, and the answer read as complete. SAM.gov writes "US COAST GUARD", "DEPT OF DEFENSE EDUCATION ACTIVITY (DODEA)", "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)" and 195 office names with doubled spaces ("DLA  AVIATION AT OGDEN, UT"), and posts Corps of Engineers districts as "ENDIST" offices. Agency "U.S. Coast Guard" found 4 of 395 active Coast Guard notices (only an office spelled "U.S. COAST GUARD"; `summarize_opportunities` 1 of 211 open ones), "DLA Aviation at Ogden" found 34 of about 500, and "U.S. Army Corps of Engineers" (0 of 917 open), "Department of Defense Education Activity" and "Defense Advanced Research Projects Agency (DARPA)" found none, in the MCP tools, the Explorer search, overview and exports, and saved alerts. In the Explorer, "DLA Aviation at Ogden, UT" also failed the whole-name check and was split at the comma into "UT", which matches many unrelated names.
- **Fix:** a leading "U.S.", "US" or "United States" is matched with or without the prefix, and as SAM.gov's own spelling where that is a known department or sub-tier ("U.S. Coast Guard" is sub-tier "US COAST GUARD"); "Department of X" is also matched as "Dept of X" and "X, Department of"; "&" also as "and"; runs of spaces in SAM.gov's names are read as one; "Army Corps of Engineers" is searched as USACE. The text itself is still matched, so every notice it found before is still found.
- **Tests:** "natural agency spellings (\"U.S. Coast Guard\", \"U.S. Army Corps of Engineers\", \"(DARPA)\", \"Department of Defense Education Activity\") find all their notices" and "Explorer: \"U.S. Coast Guard\", \"U.S. Army Corps of Engineers\" and single-spaced office names find all their notices" (both fail before the fix). Worker **261 passed, 1 skipped**.

### 2026-12-21 Sweep Round 7: Official Agency Names

- **Silent error:** SAM.gov writes department names as "VETERANS AFFAIRS, DEPARTMENT OF" or "DEPT OF THE ARMY", and agency text is matched against those names, so an agency's official name matched nothing. `search_opportunities` with agency "Department of Veterans Affairs" said "No active notices matched" (0, against 2,216 for "Veterans Affairs"), and "Department of the Navy", "Department of Defense", "Department of Homeland Security" and "U.S. Army" did the same in the MCP tools, the Explorer search and overview, exports and saved alerts.
- **Fix:** a "Department of X" name (also "U.S. Department of X", "Dept. of X", "&" for "and") whose SAM.gov spelling is a known department or sub-tier is searched as that spelling, and "U.S. Army", "United States Navy" (etc.) are searched as "Army", "Navy". Other agency text is matched as before.
- **Tests:** "an agency's official name (\"Department of Veterans Affairs\", \"U.S. Department of the Army\") finds its notices" and "Explorer: an agency's official name (\"Department of Veterans Affairs\") finds its notices, not zero" (both fail before the fix). Worker **259 passed, 1 skipped**.

### 2026-12-21 Sweep Round 7: Archive Day in the Explorer

- **Silent error:** round 5 left notices on or past their archive date (US Eastern) out of the MCP tools' active search, but not out of the Explorer. SAM.gov archives such a notice early that morning while that day's file still lists it, yet `/api/explorer/search?keywords=75H70527Q00002&scope=active` returned it with `archived: false`; Live only overview totals and facets counted it, the "open only" view kept it, and saved alerts (which share that rule) could send it. About 75 notices a day.
- **Fix:** Live only search and overview, open only (in any scope) and every saved alert leave out notices on or past their archive date (US Eastern), using the same shared rule as `search_opportunities`. Live and Archived still finds them, shown as `archived: true` with the archive date as `archived_on` (CSV and Markdown exports say Archived), and the notice page marks them archived. Live only overview counts match Live only search.
- **Tests:** "archive day: Live only, open only, overview and search leave out a notice on its archive date (US Eastern)", "archive day: the notice page marks a live notice on its archive date as archived", and "alerts leave out notices on their archive date (US Eastern), as Live only and open only do" (all fail before the fix). Worker **257 passed, 1 skipped**.

### 2026-12-21 Sweep Round 6: Exclusion Filter Values No Record Uses

- **Silent error:** `search_exclusions` matched `state_province` exactly against the file, which stores U.S. states as 2-letter USPS codes. "Robert Edward Jones" with `state_province` "Texas" returned "No record matched" and no close-name suggestion, though his exclusion record is in El Paso, TX. The same held for any filter value no record uses: `excluding_agency_code` "Army" (the file writes USA, Department of the Army) or `country` "GER" (ISO alpha-3 is DEU) could only ever return nothing, and the answer read as a clean exclusion check.
- **Fix:** a U.S. state or territory name ("Texas", "new york", "District of Columbia") is searched as its USPS code, with a note. When a search finds nothing and its state (other than a USPS code), excluding agency code or country is used by no record in the file, the tool returns an error that says how the file writes that field instead of "No record matched". A real code that simply has no match (state "OH", agency "HHS") is still an ordinary no-match.
- **Tests:** "a U.S. state written out or a filter value no record uses never reads as a clean no-match" (fails before the fix). Worker **253 passed, 1 skipped**.

### 2026-12-21 Sweep Round 5: Expiration Day, Archive Day, "Last, First" Exclusion Names

- **Silent error:** `search_entities` still showed a registration as "Active" on its expiration date itself. 7 MOUNTAINS GSU JV 1 LLC (WDK8ZNLSLXK4) expires 2026-12-21 and was Inactive on SAM.gov at 03:30 Eastern that day (as were all five sampled registrations expiring that day, each with lastUpdateDate equal to the expiration date); the round 4 fix counted only dates before today.
- **Silent error:** SAM.gov archives a notice early on its archive date (US Eastern), but that day's file still lists it, so it was served as active until the next file. SPMYM4-27-Q-0866 (archive date 2026-12-21, deadline 16:00 UTC that day) was archived on SAM.gov at 01:07 Eastern and still came back from default search as an open solicitation; 117 notices in the 2026-12-21 file had that day's archive date.
- **Silent error:** `search_exclusions` with a person's name written "Last, First" ("Jones, Robert Edward", "Wilkerson, Ashley") returned "No record matched" for active exclusions stored as "Robert Edward Jones" and "Ashley Michelle Wilkerson"; for Jones the close-name suggestions did not include him.
- **Fix:** the expiration date (US Eastern) counts as expired; notices on or past their archive date (US Eastern) are left out of active search and counts, and `get_opportunity` notes that SAM.gov has most likely archived them; a "Last, First Middle" name (optionally with Jr./Sr.) is also searched as "First Middle Last", with a note, while company names with a comma ("Acme, Inc.") are not reordered.
- **Tests:** "a registration is shown as Inactive on its expiration date itself (US Eastern)", "a notice on its archive date (US Eastern) is not served as active; get_opportunity says SAM.gov has archived it" and "a person's name written Last, First finds the exclusion stored as First Middle Last" (all fail before the fix). Worker **252 passed, 1 skipped**; SAM Python suites **159 passed**.

### 2026-12-21 Sweep Round 4: Expired Registrations, Same-Second Versions, Unnamed Failed Links

- **Silent error:** `search_entities` returned `registrationStatus: "Active"` for registrations whose `registrationExpirationDate` had passed since the monthly file: PRODAR, INC. (VJU2RFTHHQV8) expired 2026-12-10 and is Inactive on SAM.gov, but the 2026-12-06 file lists it Active. About 750 registrations expire each day, so by the end of a month tens of thousands read as active.
- **Silent error:** two versions of a notice posted in the same second (the file's PostedDate has no fractions of a second; 101 active version groups) were ranked by notice ID, which picked SAM.gov's current version in only 48 of 97 checked pairs. SPRMM126QKA71 showed the version without "The due date is now 04 January 2027" as the latest, and the current version said "A newer version of this notice exists".
- **Silent error:** an attachment link whose HEAD or download failed for a temporary reason (5xx, 429, network error) was in neither `files` nor `skipped`, so the bundle and the hosted answer read as complete until a later run succeeded (and never, after the 7-day retry window).
- **Fix:** a registration listed Active whose expiration date (US Eastern) has passed is shown as Inactive with a `registrationStatusNote` and a note saying the Active filter and totals follow the file; `get_opportunity` lists versions posted in the same second in `same_second_versions` and says SAM.gov's file cannot tell which is newer instead of calling one newer; the attachments job records every temporarily failed link in `skipped` (`transient_head_http_500`, `transient_dl_http_503`, `transient_error:...`), and the hosted note names unread links by number and says they are retried.
- **Tests:** Worker tests "a registration listed Active whose expiration date passed since the file is shown as Inactive, with a note", "versions posted in the same second are flagged instead of one being called newer" and the extended "get_opportunity says when a bundle stopped at the time limit or skipped files"; `test_links_that_fail_for_a_temporary_reason_are_named_in_the_bundle` (tests/test_sam_attachments_sync.py). Worker **249 passed, 1 skipped**; SAM Python suites **302 passed**.

### 2026-12-21 Sweep Round 3: XFA Forms and PDF Portfolios Shown as OK

- **Silent error:** 197 dynamic (XFA) form PDFs (DD 254s, CDRLs, subcontracting plans, a Q&A) were status "ok" with 713 characters of the viewer's "Please wait... If this message is not eventually replaced..." text; the form's content lives in its XFA, which was never read.
- **Silent error:** about 110 PDF portfolios (DLA letter RFQs, CDRLs, quality assurance provisions, drawing sets, a Q&A) were status "ok" with 131 characters of "open this PDF portfolio in Adobe Reader"; the documents are embedded files inside the portfolio, never extracted.
- **Silent error:** files the extractor could not open at all (.doc, .xls, .pptx, damaged or mislabeled DOCX/XLSX, unsupported types) sit in bundles with an error status, but the notes named only empty PDFs, so "No text could be extracted from 1 of 5 attachments" read as the whole gap.
- **Fix:** the attachments job reads an XFA form's template text and filled-in values, extracts each document inside a portfolio as its own file (`portfolio.pdf/member.pdf`, like zip members), never keeps the viewer message, and marks a file with nothing else `no_text_extracted` and a file with a placeholder page among real pages `partly_unreadable`. The hosted tool labels those files `no_text_extracted` or `partly_unreadable` with a note, and names every file it could not read at all.
- **Tests:** `test_xfa_form_text_is_read_instead_of_the_viewer_message`, `test_placeholder_only_pdf_is_never_ok`, `test_cached_placeholder_pdfs_are_re_extracted`, `test_pdf_portfolio_documents_are_extracted` (tests/test_sam_attachments_sync.py) and the Worker tests "get_opportunity labels XFA forms and PDF portfolios whose text is only 'open in Adobe Reader'" and "get_opportunity names attachments the extractor could not open at all". Worker **247 passed, 1 skipped**; SAM Python suites **211 passed**.

### 2026-12-21 Sweep Round 2: Unreadable or Partly Extracted Attachments Shown as OK

- **Silent error:** 564 attachment PDFs had a text layer of glyph codes (fonts with no character map), about 45,000 control characters per file, served as status "ok": 296 on every page, the rest on some pages. Most were wage determinations; others were forms, checklists and equipment cut sheets. A few used a symbol-encoded font whose letters come out as U+F000 + ASCII.
- **Silent error:** DOCX text in text boxes, content controls and nested tables was dropped while the file stayed "ok"; VA SF-30 amendments, whose text is all in text boxes, came out as 0 to 295 characters instead of about 4,000 (65 DOCX files were "ok" with no text).
- **Silent error:** round 1 fixed PDFs with no text at all, but 768 PDFs kept some text and had other image-less pages that were never OCRed (the old extractor dropped them), still "ok": a 110-page solicitation kept 2 pages, a 631-page amendment 5.
- **Silent error:** a page whose OCR timed out was dropped like a blank page; a 30-page drawing set lost pages 1-5 and stayed "ok_ocr".
- **Silent error:** a bundle that stopped at the per-notice time limit read as complete: a 205-link notice answered "9 of 148 attachments" with no word about the 56 links not yet read or the oversized drawing set it skipped (both only in `attachments.skipped`).
- **Fix:** the attachments job sends pages of glyph codes to OCR and never keeps them as text, shifts symbol-font text back to ASCII, marks a file whose unreadable pages OCR could not recover `partly_unreadable` and names the pages, names pages where OCR did not finish and marks the file partial, extracts DOCX text boxes, content controls and nested tables, and never marks a DOCX, XLSX or text file with no text "ok" (`no_text_extracted`). The hosted tool labels the file `no_text_extracted` (every page) or `partly_unreadable` (some pages: glyph codes, marked in the text, or pages never OCRed), and adds a note naming the files with the sam.gov link. It also adds notes for links not yet read at the time limit and for skipped files, by name.
- **Tests:** `test_unreadable_text_layer_goes_to_ocr`, `test_unreadable_pages_are_never_kept_as_text`, `test_symbol_font_text_is_shifted_back_to_ascii`, `test_readable_text_with_stray_codes_stays_ok`, `test_cached_unreadable_pdfs_are_re_extracted`, `test_docx_text_boxes_are_extracted`, `test_cached_pdfs_with_pages_never_ocred_are_re_extracted`, `test_ocr_that_does_not_finish_is_not_a_blank_page`, `test_docx_with_no_text_is_never_ok` (tests/test_sam_attachments_sync.py) and the Worker tests "get_opportunity labels attachment text that is glyph codes", "get_opportunity flags PDFs whose image-less pages were never OCRed" , "cleanAttachmentText keeps readable text that has a few stray glyph codes or bullets" and "get_opportunity says when a bundle stopped at the time limit or skipped files". Worker **245 passed, 1 skipped**; SAM Python suites **207 passed**.

### 2026-12-21 Sweep: Attachments With No Text Shown as OK

- **Silent error:** 534 attachment PDFs (3,702 pages) had no extracted text but status "ok"; `get_opportunity` listed them as `chars: 0, status: ok` with no note. Most were wage determinations; others were a QASP, amendments and conformed solicitations. Pages with no text layer went to OCR only when they listed an image, and these PDFs draw text as vector paths or nested images.
- **Fix:** the attachments job sends every page with (almost) no text to OCR and never marks a PDF with no text "ok". The hosted tool labels any attachment with no text `no_text_extracted` and adds a note naming the files and pointing to sam.gov.
- **Tests:** `test_image_less_pdf_with_no_text_layer_goes_to_ocr`, `test_pdf_with_no_text_at_all_is_never_ok`, `test_text_pdf_stays_ok_and_only_empty_pages_are_ocred`, `test_cached_empty_ok_pdfs_are_re_extracted` (tests/test_sam_attachments_sync.py) and the Worker test "get_opportunity never reports an attachment with no extracted text as ok". Worker **241 passed, 1 skipped**; SAM Python suites **198 passed**.

### 2026-12-19 Night: Plain-Words Errors (#447)

- **Per-minute limit P2:** past the hosted limit, a call got a protocol error with no request id; it now gets the plain limit message as a tool error for that call. Unknown tool names read plainly (released hosted 1.3.25).
- **Tests:** Worker **241 passed, 0 failed**.

### 2026-12-19 Evening: Stale Warning, Small-Business Flag, Own-Call Labeling (#432, #434, #437, #443)

- **False stale warning:** every answer carried a "stale data" warning once a day though the data was current; fixed (#432).
- **Small-business flag:** entities with a NAICS size exception showed no small-business flag; now shown (#434). Verified: flag Y with the exception noted.
- **Typo deadlines:** notices with an impossible response deadline were treated as closed and hidden from open searches; they now stay visible (#434, released 1.3.23).
- **Usage counts:** my own test calls are kept out of usage counts (#443, released 1.3.24).

### 2026-12-19 Overnight Audit: Attachments and Archive Completeness

- **Attachments stall P0:** no new attachment text was available from 12-17; fixed (#414). Verified with newest posted date 12-19.
- **Archive completeness:** zero missing weekdays in the archive from 2021-01-01 to 2026-12-18; low days are holidays and recent days.

### 2026-12-16 Claude Opus 5.5 Round 2 Audit Fixes

- **Overnight gap P1:** with `include_archived=true`, about 1,909 notices with yesterday's archive date disappeared from search and summaries between 00:00 and 06:16 UTC. Fixed.
- **Verification:** Hosted Worker **233 passed, 0 failed** (`tsc --noEmit` clean).

### 2026-12-16 Claude Opus 5.5 Adversarial Audit & Attachment Fixes (`58fb5ff`)

- **Fresh-eyes P0–P3 audit (SAM.gov, eCFR, Daily Email Alerts, attachments):** **0 P0 bugs**, clean Daily Email Alerts, clean eCFR. 1 live P1 (attachment extraction), 5 P2s and 5 P3s found and fixed.
- **Search and summaries:** archived no-response counts keep notices with a blank NAICS, `%` and `_` in agency text match literally in the MCP tools, Explorer and alerts, and a notice whose attachments were all skipped says so.
- **Attachments:** partial PDF text is no longer lost when OCR times out (13 solicitation PDFs were affected), temporary download errors are tried again, `.xlsm` text is extracted, and text files in other encodings read correctly.
- **Verification:** Hosted Worker **233 passed, 0 failed** (`tsc --noEmit` clean).

### 2026-12-16 Wave 9 Faster SBA and NAICS Entity Searches (`d62b67e`)

- **Speed:** `search_entities` by SBA certification or 6-digit NAICS, with or without a state, is much faster.
- **Answers:** agency, set-aside and notice-type summaries by NAICS keep the `(blank)` row (`DOD`+`naics` top=25 shows `(blank): 69,221` at #2), and a 2-letter name such as "GE" lists `GE LLC` first.
- **Verification:** Hosted Worker **231 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**. Live cold checks on `sam.1102tools.com`: `any_naics=541611` (79k rows) **75ms**, `any_naics=541512`+`VA` **82ms**, `any_naics=541511` page 200 **88ms**, `any_naics=541511` 1.1–10.9s → **123ms**, `SBA=XX` 823ms → **91ms**, `SBA=A9` page 200 **90ms**, `SBA=A9`+`VA` **124ms**, `SBA=A6`+`CA` **128ms**.

### 2026-12-16 Wave 8 Faster Summaries and Explorer Changes (`3ff6d88`)

- **Speed:** all 10 unfiltered `summarize_opportunities` breakdowns, sub-agency searches (such as `DISA`, `FEMA`, `NAVFAC`, `USACE`), and place-of-performance, PSC and date filters over the archive are faster.
- **Explorer:** `/api/explorer/changes` leaves out the full text differences by default (`?include_diffs=1` returns them), so it loads faster.
- **Verification:** Hosted Worker **229 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**. Live cold verification on `sam.1102tools.com`: unfiltered `psc` 4.1s → **162ms**, `sub_tier` 3.5s → **186ms**, `office` 4.1s → **209ms**, `pop_state` 3.7s → **176ms**, `office_state` 2.7s → **212ms**; `DOD`+`naics` 3.0s → **165ms**, `VA`+`naics` 4.95s → **156ms**, `SBA`+`naics` 1.56s → **192ms**; `DISA` **109ms**, `FEMA` 6.8s → **117ms**, `IRS` 3.2s → **121ms**, `NIH` 2.4s → **127ms**, `CBP` 8.4s → **196ms**, `USACE` 1.65s → **217ms**, `AFMC` 6.9s → **225ms**, `NAVFAC` 969ms → **375ms**; `psc=D3` **148ms**; `pop_state=VA` 1.18s → **475ms**; Explorer `/changes?agency=USACE` 612ms / 140 KB → **154ms / 3.5 KB gzip**; `/overview?agency=USACE` 2.07s → **413ms**.

### 2026-12-16 Wave 7 Speed Fixes (`9f71d54`)

- **Speed:** archive keyword searches, summaries, deadline filters, several notice types in one search, solicitation-number lookups, and short or broad company names are faster, and slow archive searches no longer hold up `get_opportunity`.
- **Input check:** a one-character name search gets a clear error.
- **Verification:** Hosted Worker **227 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**. Live verification on `sam.1102tools.com`: 5× concurrent broad archive FTS burst improved from 5/5 504 timeouts → **5/5 OK (2.08–4.67s, 0 err)** while concurrent `get_opportunity` finished in **319ms**; active `solicitation_number` 1.5–4.4s → **197ms**; `NAVFAC`+deadline 10.1s timeout → **432ms**; `VA` `sub_tier` 10.2s timeout → **548ms**; `DOD` `sub_tier` 10.2s timeout → **1.80s**; multi-`notice_types` 4.2s → **486ms**; FTS `construction`+`pop_state=VA` 4.16s → **380ms**; `solutions`+`Z2` 11.9s → **396ms**; `A3`+`Z2` 6.6s → **338ms**; `A3`+`CA` 2.49s → **165ms**; `GE` 5.13s → **333ms**; `A` 27.3s → **135ms** clean error; unfiltered exclusions 682ms → **104ms**; Explorer `/changes?keywords=services&agency=DOD` 215 KB → **9.5 KB gzip**.

### 2026-12-16 Wave 6 Archive and Explorer Speed Fixes (`5854d18`, `36554c5`)

- **Speed:** a 38-query live sweep of every MCP tool and the Explorer found active searches fast (`<500ms`) and some 6-year archive searches slow (`1.6s–4.9s`, with a few 10s timeouts). Archive searches and summaries by department or agency, monthly summaries, and Explorer changes are now faster.
- **Verification:** Hosted Worker **218 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**. Live verification on `sam.1102tools.com`: `VA` archived 2021+ ~2.5s → **449ms**, `USACE` archived 2022+ ~6.1s → **1.68s**, `USACE`+`TX` pop-state >10s timeout → **936ms**, `summarize_opportunities(posted_month, posted_from=2021-01-01)` 2.76s → **126ms**, `get_opportunity` archived → **121ms**, Explorer `/changes?agency=VA` 1.38s → **285ms**, Explorer `/changes?agency=DOD` (362k rows) → **255ms**, Explorer `/search?scope=archived&agency=VA` → **175ms**, Explorer `/search?scope=both&agency=USACE` ~6.2s → **1.61s**.

### 2026-12-16 Wave 5 Extreme-Path Sweep (`c0a480d`)

- **Live 29-query extreme sweep:** page 1000 pagination, 4-filter entity combinations, inactive entities, remaining SBA codes, and 6-year archived opportunities. 22/23 entity and exclusion checks finished `<500ms` with 0 errors.
- **Fix:** entity searches by state and business type together are faster.
- **Verification:** Hosted Worker **216 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**. Live verification on `sam.1102tools.com`: `TX`+`Z1`+`QF` 2.65s → 1.38s, `TX`+`QF` 519ms → 233ms, `VA`+`8W` 195ms, `CA`+`2X` 105ms.

### 2026-12-16 Wave 4 Multi-Filter Entity Speed Fixes (`cb3f967`)

- **Live 38-query sweep:** deep pagination (page 50–100), inactive entities, names with ampersands and punctuation (`AT&T`, `B&H`, `L3Harris`, `J.P. Morgan`), and multi-filter exclusion searches all ran `<500ms` (0 queries `>=2s`).
- **Fixes:** entity searches that combine NAICS with SBA certification, business type or registration purpose, or a name with a purpose, are faster.
- **Verification:** Hosted Worker **216 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**. Live verification on `sam.1102tools.com`: `any_naics=5415`+`2X` overload → 505ms, `primary_naics=541`+`QF` 1.76s → 639ms, `any_naics=5415`+`A9` 1.82s → 653ms, `any_naics=541512`+`A6` 690ms → 295ms, `solutions`+`Z3` → 327ms.

### 2026-12-16 Wave 3 Entity Speed Sweep (`a5e314d`)

- **Fixes:** short names ("GE Corp", "3M"), names combined with an SBA code, and 4-digit NAICS entity searches are faster and no longer fail under load. 40 simultaneous identical `search_entities` calls succeeded 40/40 in 152ms total.
- **Verification:** Hosted Worker **215 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**. The same 44-query live sweep improved from 17 `<500ms` / 13 overload errors to **30 `<500ms` / 0 non-name errors** (`tech`+`A6` 4.0s → `<500ms`, `any_naics=5415` 2.1s → `<500ms`, `Z1`+`VA` 1.5s → `<500ms`, `GE Corp` 7.55s → 2.99s, `solutions` 2.78s → 1.88s).

### 2026-12-16 Wave 2 Entity and Exclusion Speed (`aa3f2d2`)

- **Speed:** entity searches by state, purpose or state plus NAICS, and exclusion searches by program, classification, agency or country, are faster.
- **Verification:** Hosted Worker **214 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**. Live verification on `sam.1102tools.com`: 8-call cold parallel big-state + NAICS burst finished **8/8 in 105ms total** (83–94ms each), `purpose_of_registration=Z3` dropped from 14.6s → 272ms, `primary_naics=5415` + `state_code=VA` dropped from 2.7s → 171ms, and all exclusion filter checks (`Procurement`, `Vessel`, `DLA`, `HHS`, `USA`, `WY`) ran in 87–284ms.

### 2026-12-16 Wave 1 Entity and Exclusion Fixes (`b92fc03`)

- **Speed:** entity searches with a rare business type, a broad NAICS prefix or only a state, and exclusion searches by state, are faster.
- **Close-name suggestions:** a one-letter typo in a company name now finds the right company.
- **Verification:** Hosted Worker **213 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed**. Live verification on `sam.1102tools.com`: `business_type_code=A3` 13.9s → 315ms, `primary_naics=99` 8.5s → 148ms, `any_naics=99` HTTP 429 overload → 194ms, `state_code=ZZ` 3.84s → 163ms, `state_code=WY` page 20 → 116ms, `sba_business_type_code=A9` 1.92s → 976ms, `exclusions(state_province=WY)` → 80ms, and 5/5 major contractor 1-char typos (`Palantr Technologies`, `Carahsoft Technlogy`, `ManTech Internatonal`, `Lockheed Martn`, `Booz Alen Hamilton`) resolved as #1 suggestion in 246–451ms with `possibleMatchDegraded: null`.

### 2026-12-16 `search_entities` Speed and Error Labels (`debe955`)

- **Speed:** filtered entity searches (NAICS with a state, business type) that were slow or failed under load now answer quickly.
- **Error labels:** `get_opportunity` input mistakes (a bad `notice_id`, a missing attachment filename) are recorded as `bad_input` or `not_found` instead of `tool_error`.
- **Verification:** Hosted Worker **212 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean), shared `edge.test.ts` **43 passed, 0 failed**, all sibling Worker test suites passed, `tests/test_sam_public_parity.py` **12 passed**, and live checks on `sam.1102tools.com`: 8/8 parallel uncached `search_entities` calls in ~2.05s, `primary_naics=541512` + `state_code=WY` ~24.3s → ~269ms, `business_type_code=2X` ~7.8s → ~177ms.

### 2026-12-16 6-Year Silent Edits Backfill, Rounds 1–3 Audits, Explorer Polish & MCP Polish (`c30a2a1`, `8521e00`, `3d70591`, `24cfef5`)

- **6-Year Silent Edits & Rounds 1–2 Audits (`c30a2a1`):** 6 years of version-to-version and in-place edits are searchable (`601,837` edits). Common keywords (`contract`, `solicitation`, `amendment`) no longer time out (P0, now `<1s`); `get_opportunity` `revision_history` covers the whole solicitation version chain; `/changes` takes `date_from`/`date_to` and reports `has_more`/`max_window`; fixed the edits view's statistics, scrolling and paging in the Explorer.
- **Round 3 Agency Acronym & Copy Polish (`8521e00`):** Added whole-input federal agency acronym expansion (`AGENCY_ACRONYM_MAP` + `expandAgencyTerms()` for 50+ federal acronyms including `DHS`, `USACE` `ENDIST`, `EPA`, `ICE`, `IRS`, `USPS`, `CBP`, `DOJ`, `GSA`, `SBA`, `ED`, `DOC`, `NOAA`) aligned 1:1 with `archiveRollupSpec()` for exact `/overview === /search` parity and zero false substring collisions; updated stale `"in-place"` copy in `tools.ts` + `tools-contract.json` and Explorer FAQ/JSON-LD, strict `isValidYmd()` URL validation, `aac_code`/`cgac` `FIELD_LABELS`, `description_length` `chars` formatting, and 16px mobile filter inputs.
- **Full Explorer & 9-MCP Polish (`3d70591`, `24cfef5`):** Stripped contradictory attachment-unavailable note on `/api/explorer/notice`, formatted `/export.md` award amounts as USD currency, added `notice_type`/`psc_code` export filename slugs, rejected `page_start > page_end` (HTTP 400), added `Allow: GET` on `/health` 405, made `search_entities` (`registration_status`, `purpose_of_registration`) and `search_exclusions` (`classification`, `exclusion_program`) enum filters case-insensitive, and added `Allowed:` parameter lists to `search_exclusions` unknown-argument errors.
- **Verification:** Hosted Worker **211 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean); live API, MCP, and Playwright desktop/mobile regression sweeps confirmed **0 P0 / 0 P1 / 0 regressions**.

### 2026-12-15 6-Year Archive, Rounds 1–4 P0/P1 Audits (`0fe3dee`)

- Four read-only P0/P1 audit rounds across Worker code, the Explorer and live probes. All confirmed P1s fixed, and archived searches by deadline are faster.
- **Verification:** Hosted Worker **206 passed, 0 failed** (`tsc --noEmit` + `tools-contract.json` clean); the Round 4 final live sweep confirmed **0 P0 / 0 P1** across 15 heavy multi-filter queries (94ms–2.1s, 22x–55x faster on archived deadline queries).

### 2026-12-14 Round 2 P0–P2 Audit Maintenance (`1.0.20` / hosted `1.3.17`)

- Synced `_pacing.py` from `shared/federal_api_pacing.py`, hardened hosted Worker tools/alerts/exclusions/Explorer API (`deploy/sam-gov/src/`), and updated `deploy/sam-gov/tools-contract.json`.
- **Verification:** Offline Python **844 passed, 374 skipped, 0 failed**; Worker **195 passed, 0 failed**; shared `deploy/shared/edge.test.ts` (**43 passed**) green.

### 2026-12-14 Silent-Error Audit & Fixes (Local Round 11 & Hosted `1.3.15`)

- Fixed 9 local silent-error findings (multi-record UEIs and SBA lapsed status in `vendor_responsibility_check`, exclusion truncation/shape guards, empty 200 and Content-Type handling, `agency_keyword` and `zip_code` edge cases, empty UEI/CAGE errors, shared `include_sections` validation, input range guards, and `SET_ASIDE_CODES` parity) with 30 new tests (now consolidated in `tests/test_audit_regressions.py`).
- Fixed 10 hosted Worker silent-error findings in `test/silent-error-audit.test.ts` (string-form array filters with `include_archived`, 2–5 digit entity NAICS prefixes, `ftsQuery` operator/symbol warnings, hourly cache bucketing, deadline sort order, `possibleNameMatches` degraded/truncation flags, and `%`/`_` agency wildcard escaping).

Earlier audit rounds and fixes are in this file's git history and in [changelog.md](changelog.md).
