# Grants.gov MCP: Testing

282 regression tests run offline on every change: 133 for the hosted Worker (`deploy/grants-gov/test`) and 149 for the daily loader (`tests/test_grants_gov_loader.py`). This server is hosted only, so there is no Python package to test. [tests/README.md](tests/README.md) says what each file covers.

## What is tested

- **Statuses and dates.** Open, forecasted, closed and archived follow each record's dates in US Eastern time, on both sides of midnight.
- **Agencies.** Every agency code and name in Grants.gov's file is searched by its code and by its name, and every listed full name and abbreviation must give exactly its agency's codes. Offices with no code of their own must find the opportunities that name them.
- **Keywords.** Whole words with their plural or singular, a reviewed list of words for one subject, compound spellings, terms with a slash or a numeral, filler words and questions, pasted titles, symbols, and odd input, on both kinds of keyword index.
- **Counts.** Each group of `summarize_grants` by agency or sub-agency must equal what `search_grants` finds for it.
- **Answers that say what is missing.** Texts the file cuts off, contact fields it leaves out, filters that drop records, and an old file.
- **Attachments.** The list and text of each opportunity's attachments, paging to the last character, search with snippets, one file attached to many opportunities, and what is said before any are loaded, when they cannot be read, and when they cannot be searched.
- **The hosted service.** Both MCP protocol versions, limits, cached answers and their midnight limit, and what happens when a database cannot be read.
- **What the call log keeps.** Filter names, note codes and a rough count from fixed lists; a test sends marked values through every tool and checks that none reach the log.
- **The loader.** Reading the daily file, refusing a bad one or one whose format changed in any stored field, and swapping it in whole.

## How to run the tests

```sh
cd deploy/grants-gov && npm ci && npm run check && npm test
uv run --no-project --python 3.12 --with pytest pytest -q tests/test_grants_gov_loader.py   # from the repo root
```

## Known limits

- **Texts cut off by the file.** The file cuts long texts at fixed lengths and does not mark them. The server estimates which ones reached the limit, so a few cut texts are not marked and a few whole ones are.
- **Offices with no code of their own.** Grants.gov files NIH's institutes, and some other offices (EERE, the Office of Minority Health), under their parent's code. A search for one finds the opportunities that name it or, for an institute, have its assistance listing. One that does neither is missed, and the answer says so and gives the parent's code.
- **Education's programs under other departments.** Since March 2026 Grants.gov files some Department of Education programs under Labor and HHS codes. They are found, and counted by `summarize_grants`, under both departments, and the answer says so.
- **Pasted titles.** 143 of 83,823 titles, none of them open, do not find their own opportunity when pasted whole. Each has a dash attached to the front of a word after a space ("Social and Economic Development Strategies -SEDS"), which is how a word is left out; the note names the word.
- **Words, not phrases.** Every word must appear, anywhere in the opportunity, so "land grant" finds 1,558 and "land grant" in double quotes 285. Two spaced words also find more than their joined spelling ("health care" 6,456, "healthcare" 3,553).
- **Words in attachments.** `search_attachments` needs every word in one attachment, anywhere in it, so words of an unquoted search can be far apart in a long announcement; double quotes keep them together. It covers open and forecasted opportunities, and many have no attachment with text.
- **Related words.** Only plurals and a short reviewed list find each other. "education" does not find "educational", nor "environment" "environmental"; `environment*` finds both.
- **Shared letters.** A short name goes to the well-known agency (NEA to the National Endowment for the Arts); the answer names the other offices with those letters and their codes. `USDOT` is the Treasury's code on Grants.gov and is read as that, with a note.

### Known and not fixed (P3)

- Characters damaged in Grants.gov's own data hide a word from search in 134 records.
- About 5 records lose a symbol written in an old symbol font (a "greater than or equal" sign, for example).
- Opportunity 329992 has the number "-", so it can only be read by ID.
- A few test or unnamed agencies (ECP, GDIT, IVV) show as their bare codes.
- A corrected file posted again under the same date is not picked up.
- An assistance listing number that does not exist gives zero without saying the number is unknown.
- A deeply nested argument (about 40 KB) gives a server error instead of a refusal.
- `/health` shows more operational detail than the other servers' does.
- Limit messages give the number and do not link to the limits page.
- Whole numbers too large to be exact are refused as "must be a whole number".
- "USGS" and "NRCS" as keywords also find "USG" and "NRC". "CESUs", "LOIs", "APIs" and "bureaus" do not find their singular, nor do a few rare plurals ("synopses", "addenda").
- "US" does not find "U.S.", "woman-owned" does not find "women-owned", and "on site" loses its "on" as a filler word.
- "Or" and "Not" in title case ("Rural Or Tribal") are required as words.
- As an agency, "ARS" is an office of the State Department, "VHA" one Veterans Affairs office and "ARC" a NASA center; the answer names the office. "health" matches every agency with the word in its name.
- As an agency, "EPA Region 5", "NOAA Sea Grant", "Department of Defense Army" and names with a letter wrong find little or nothing.
- The note on forecasts whose date has passed counts all matches and not only the page shown, and `summarize_grants` suggests raising `top` when it is already 100.
- The loader accepts a file that is missing exactly half the forecasts, agency codes written with dots, and a renamed field on a first load, when there is no earlier data to compare with.

## History

### 2026-12-29 Attachment Text and Search

`get_grant` lists an opportunity's attachments and reads one a part at a time, and a new tool, `search_attachments`, searches inside them. Files are read on a schedule, never when someone asks.

- **Search.** Keywords are read by the same code as in `search_grants`. The best match comes first. A file attached to several opportunities, such as a standard form, counts for one of them, and those that match only by it come last, with a note.
- **When something is missing.** Before any attachments are loaded, or when they cannot be read, the opportunity is still answered in full and a note says so. An answer that says they could not be read is not cached.
- **Checked on real text:** 1,112 attachments of 438 open and forecasted opportunities (957 distinct texts, up to 693,901 characters), on a laptop. 20 searches, each run five times, took a median of 5 to 45 ms, about 165 ms for "the"; first runs took up to about 180 ms. Every attachment, read in parts of 50,000 characters, came back whole.
- **Verification:** 20 new tests (19 in `attachments.test.ts`). Worker 133 passed, shared edge 86 passed, type check and dry run clean.

### 2026-12-29 Bug-Hunt Round 2

Two read-only passes over the release with round 1's fixes: one on keywords and agencies against a direct scan of the data, one on whether round 1's thirteen fixes hold and what they broke. Twelve held. The thirteenth, the loader's format check, covered only some fields, and three of the keyword fixes had side effects (items 1, 2 and 3 below). No P0. Eleven items were fixed in two pull requests: #657 (keywords and the loader) and #658 (agencies, notes and descriptions).

| # | Severity | What was wrong | Fix and test |
|---|---|---|---|
| 1 | P1 | "AI/AN health" (American Indian/Alaska Native) returned artificial intelligence grants: the slash split it and "an" was dropped as a filler word | AI/AN, HIV/AIDS, K/T and 9/11 are one term each; `cancer/lung` is still two words. `keywords.test.ts`: "AI/AN, HIV/AIDS, K/T and 9/11 are one term each..." |
| 2 | P2 | 370 of 83,823 titles, pasted whole, left out one of their own words, because a dash after a parenthesis or NOT in capitals was read as "leave out" | A minus leaves a word out only at the start or after a space, and "DO NOT APPLY" is text. **Partly fixed:** 143 titles remain (see Known limits). `keywords.test.ts`: "a dash inside a pasted title leaves nothing out..." |
| 3 | P2 | "Phase I" and "Title I" lost the I | A numeral or letter stays beside its word, and I and 1 find each other. `keywords.test.ts`: "Phase I, Title I, Part B and Type 1 keep their numeral or letter..." |
| 4 | P1 | "Department of Education" missed 30 of its opportunities, Upward Bound among them, that Grants.gov files under Labor and HHS codes | They are found and counted under both, and a note says how many. `agencies.test.ts`: "the Department of Education includes its offices..."; `answers.test.ts`: "Education's opportunities filed under Labor..." |
| 5 | P1 | An NIH institute gave all of NIH, and the note's advice for narrowing lost most of its grants (NIGMS: 0 of 11 open) | An institute finds the opportunities that name it or have its assistance listing. `answers.test.ts`: "an NIH institute given as agency..." |
| 6 | P1 | "arts" matched "state-of-the-art" (2,091, of which 891 say "arts"), and "works" matched "work" | Neither does now. `keywords.test.ts`: "arts does not match state-of-the-art, nor works work" |
| 7 | P1 | Words for one subject no longer found each other ("genetics" and "genetic", "nurse" and "nursing", "farming" and "farm") | A short reviewed list joins them; double quotes ask for the word itself. `keywords.test.ts`: "words for one subject find each other both ways..." |
| 8 | P2 | The tool descriptions still said word endings match loosely | They say what matches, and name `*` and the minus sign. `answers.test.ts`: "the descriptions say how keywords and agencies are read now"; `worker.test.ts` compares them with the contract |
| 9 | P2 | Pasted questions gave zero, as did "NSF grants" and "NIH and NSF" as agencies; "501c3" and "PhD" missed their other spellings; "service" matched 32 agencies | Question words are not required, spellings find each other, a list gives each agency, and a word many agencies share matches none and says why. `keywords.test.ts`: "a question finds what its subject finds...", "501c3 and 501(c)(3)...", "ALN 10.310 and CFDA 10.310..."; `agencies.test.ts`: "two agencies in one text...", "words such as grants after an agency...", "words that many agencies share...", "a long list is not matched part by part..."; `answers.test.ts`: "a list of agencies and a name too general..." |
| 10 | P2 | EERE, DHHS, Office of Minority Health, NIDILRR and CESU gave zero as agencies, and "Veterans Administration" gave one office | DHHS and Veterans Administration are HHS and VA; the others find the opportunities that name them. `agencies.test.ts`: "other names people use..."; `answers.test.ts`: "an office that is only named in the text..." |
| 11 | P2 | The loader accepted a file with the description, assistance listings or forecast dates renamed | The format check covers every stored field, for forecasts and posted opportunities apart. `test_grants_gov_loader.py`: `test_the_format_check_covers_every_stored_field`, `test_forecasts_that_are_posted_may_lose_their_estimated_dates` |

Live examples on the release with both parts, file of 2026-12-29. "Open" is posted and forecasted; "all" is every status. "Before" is the release after round 1.

| Search | Before: open / all | Now: open / all |
|---|---|---|
| keywords `AI/AN health` | 71 / 789 | 22 / 224 |
| keywords `SBIR Phase I` | 8 / 452 | 4 / 337 |
| keywords `Title I schools` | 3 / 438 | 0 / 41 |
| keywords `arts` | 50 / 2,091 | 20 / 891 |
| keywords `farming` | 0 / 134 | 7 / 1,025 |
| keywords `genetics` | 11 / 459 | 48 / 1,401 |
| keywords `What grants are available for rural hospitals?` | 0 / 7 | 4 / 148, as `rural hospitals` |
| keywords `501c3` | 0 / 17 | 9 / 734, as `501(c)(3)` |
| keywords `Rural Communities Opioid Response Program (RCORP)-Technical Assistance` | 0 / 2, without its own | 0 / 9, its own first |
| keywords `cancer -lung` | 77 / 2,252 | 77 / 2,252 |
| agency `Department of Education` | 2 / 1,677 | 3 / 1,707 |
| agency `NIGMS` | 619 / 12,886, all of NIH | 61 / 835 |
| agency `NCI` | 619 / 12,886, all of NIH | 141 / 2,735 |
| agency `NSF grants` | 0 / 0 | 110 / 1,347 |
| agency `NIH and NSF` | 0 / 0 | 729 / 14,233 |
| agency `service` | 938 / 39,592 | 0 / 0, with a note |
| agency `EERE` | 0 / 0 | 1 / 720 |
| agency `DHHS` | 0 / 0 | 902 / 23,996, as `HHS` |
| agency `Office of Minority Health` | 0 / 0 | 5 / 48 |
| agency `Veterans Administration` | 0 / 1 | 3 / 136 |

- **Changed on purpose:** "HIV/AIDS" means that term only (1,752; "HIV AIDS" finds 2,441), and "US Department of Education" gives 1,707 where round 1 gave 1,677.
- **Checked on the full data:** apart from the changes above, about 3,700 agency codes, names and combinations match the same codes as before, and 268 agency and sub-agency groups each equal a search. The loader refuses 20 altered copies of the real file, accepts the unaltered one, and accepts one in which only the root element is renamed, which loads correctly.
- **Verification:** 26 new tests, 19 for the Worker and 7 for the loader. Worker 113 passed, loader 149 passed, shared edge 86 passed, type check and dry run clean.

### 2026-12-29 Outcome Counts

The call log now says, for each call, which filters were used (names only), which kinds of note the answer carried and roughly how many opportunities matched, so repeated trouble can be found without keeping what anyone typed. Every note in the code has a fixed code (`deploy/grants-gov/src/notes.ts`), and a note without one fails the type check or `outcomes.test.ts`. The privacy notice says what is kept. Answers are unchanged.

- **Verification:** 7 new tests. Worker 94 passed, loader 142 passed, shared edge 86 passed, type check and dry run clean.

### 2026-12-29 Bug-Hunt Round 1

The first bug hunt: four read-only passes compared the loaded data with the file, searches with Grants.gov's own, statuses and totals with its counts, and the service under odd input and failures. All records matched the file. No P0. Thirteen items were fixed in two pull requests, A (keywords and the loader) and B (agencies, answers and the cache).

| # | Severity | What was wrong | Fix and test |
|---|---|---|---|
| 1 | P1 | Full agency names gave zero because the file cuts names at 50 characters (SAMHSA 0 of 623) or files an agency under several codes (NOAA 0 of 11 open); common spellings ("US Department of Education", "Justice Department", "HHS-NIH") gave zero, and "U.S. DOT" 6 of 12 | Names are compared in one tolerant spelling, with a reviewed list of full names and abbreviations. `agencies.test.ts`: "every agency is found by its code...", "every listed full name...", "full names the file cuts...", "an agency filed under several codes...", "common spellings..." |
| 2 | P2 | Short names matched letters inside other codes: NCI gave 7 CDC grants, NEA 2 from the State Department, War the Navy | A known abbreviation outranks parts of codes, and notes say which agencies were included and how to narrow. `agencies.test.ts`: "a short name means the well-known agency..." |
| 3 | P1 | Keywords matched unrelated words that share a stem ("organic", "universal") | The index holds whole words, and a search adds only a word's plural or singular. `keywords.test.ts`: "a word does not match an unrelated word with the same stem...", "child and children, woman and women...", "the index in use is looked at on every call..."; `test_grants_gov_loader.py`: `test_the_index_holds_whole_words_so_organic_is_not_organization` |
| 4 | P2 | Spelling variants missed ("nonprofit" and "non-profit") | Joined, hyphenated and spaced spellings of a compound find each other. `keywords.test.ts`: "nonprofit, non-profit and non profit find the same...", "words side by side that are no compound are not joined..." |
| 5 | P2 | Filler words in a sentence gave zero ("grants for rural hospitals") | Filler words are not required, and a note names them. `keywords.test.ts`: "filler words do not break a search...", "filler words stay where they carry meaning..." |
| 6 | P2 | Symbols misread without a note ("-lung", "cancer/lung", "educat*") | A minus leaves a word out, a slash separates words, a final * matches a beginning, and ignored symbols are named in a note. `keywords.test.ts`: "cancer -lung leaves lung out...", "housing/homelessness is two words...", "educat* finds every word...", "title:cancer, \| and an unpaired quotation mark...", "no keywords cause a syntax error..." |
| 7 | P2 | Closing-soonest order opened with forecasts whose estimated date had passed (181 of 550) | Dates ahead come first; passed ones are marked and counted. `answers.test.ts`: "closing_soonest lists forecasts..." |
| 8 | P2 | Sub-agency counts under a department's name covered only records filed directly under it (USAID 763 of 3,074); Energy was split in two | Each group equals a search for it, and the answer says how groups overlap. `answers.test.ts`: "agency counts are whole departments...", "sub-agency counts equal a search..." |
| 9 | P2 | `min_award_ceiling` 0 dropped blank ceilings (696 of 1,355) without a note; blank text filters were ignored without a note | 0 is no minimum; a higher one says how many had no ceiling; blank filters are named. `answers.test.ts`: "min_award_ceiling 0...", "a blank keywords..." |
| 10 | P2 | Answers did not say what the file leaves out: contact name and phone, the rest of a cut text (391 records), attachments | Notes, limitations and descriptions say so, with the Grants.gov link. `answers.test.ts`: "a posted grant's contact...", "a text at the file's length limit...", "few or no keyword matches..." |
| 11 | P2 | The loader accepted a file whose format had changed | A file with unreadable dates, amounts, flags or codes, blank key fields or no forecasts is refused, and the data in use stays. `test_grants_gov_loader.py`: `test_a_file_whose_format_changed_is_refused_not_loaded_with_blank_fields`, `test_the_first_load_refuses_unreadable_values_too`, `test_an_ordinary_day_passes_the_format_check_and_logs_each_field` |
| 12 | P2 | An answer worked out across midnight could be cached with the day before's statuses for up to an hour | The limit is set from the day the call began, and every cached answer keeps it. `origin.test.ts`: the two "midnight" tests |
| 13 | P2 | A file many days old read as normal | Two or more days behind, every answer says the data is out of date. `answers.test.ts`: "a file two or more days old..." |

- **Checked on the full data:** all 713 agency codes and 712 stored names find their agency (one name did not before), and 207 of 207 listed full names and abbreviations give exactly its records (55 before, 115 of them gave zero). 821 agency and sub-agency groups equal a search for each. The order of posted and closed opportunities is unchanged. Of 391 records with a text at the file's limit, 355 are now marked.
- **Verification:** the 19 new tests for part B's items fail on the code before and pass after. With both parts together: Worker 87 passed, loader 142 passed, shared edge 86 passed, type check and dry run clean.
