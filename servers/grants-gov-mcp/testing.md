# Grants.gov MCP: Testing

236 regression tests run offline on every change: 94 for the hosted Worker (`deploy/grants-gov/test`) and 142 for the daily loader (`tests/test_grants_gov_loader.py`). This server is hosted only, so there is no Python package to test. [tests/README.md](tests/README.md) says what each file covers.

## What is tested

- **Statuses and dates.** Open, forecasted, closed and archived follow each record's dates in US Eastern time, on both sides of midnight.
- **Agencies.** Every agency code and name in Grants.gov's file is searched by its code and by its name, and every listed full name and abbreviation must give exactly its agency's codes.
- **Keywords.** Whole words with their plural or singular, compound spellings, filler words, symbols, and odd input, on both kinds of keyword index.
- **Counts.** Each group of `summarize_grants` by agency or sub-agency must equal what `search_grants` finds for it.
- **Answers that say what is missing.** Texts the file cuts off, contact fields it leaves out, filters that drop records, and an old file.
- **The hosted service.** Both MCP protocol versions, limits, cached answers and their midnight limit, and what happens when a database cannot be read.
- **What the call log keeps.** Filter names, note codes and a rough count from fixed lists; a test sends marked values through every tool and checks that none reach the log.
- **The loader.** Reading the daily file, refusing a bad one, and swapping it in whole.

## How to run the tests

```sh
cd deploy/grants-gov && npm ci && npm run check && npm test
uv run --no-project --python 3.12 --with pytest pytest -q tests/test_grants_gov_loader.py   # from the repo root
```

## Known limits

- **Texts cut off by the file.** The file cuts long texts at fixed lengths and does not mark them. The server estimates which ones reached the limit, so a few cut texts are not marked and a few whole ones are.
- **Institutes and program offices.** Grants.gov files NIH's institutes, and some other offices, under their parent's one code. A search for one gives all of the parent, and says so.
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

## History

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
