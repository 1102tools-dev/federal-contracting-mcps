# USAspending contracts copy (origin server)

Hosted USAspending keeps all 55 tools. Seventeen of them answer from this contracts-only copy instead of
passing every call to api.usaspending.gov; anything the copy cannot answer exactly (a grant, an
unsupported filter, a stale copy) still passes through. The local install is unchanged.

Status: live on the Origin for the tools `deploy/origin/usaspending.env` lists (see its comments for the tools
left out and why). `compare_live.py` is the check: it asks the copy and live USAspending the same questions and
fails on any difference (daily as `usaspending-copy-compare.timer`, and by every audit).

## Source files (checked 2026-12-18)

- `POST /api/v2/bulk_download/list_monthly_files/` with `{"agency":"all","fiscal_year":FY,"type":"contracts"}`
  names each year's file. Never guess file names on files.usaspending.gov (403, slow).
- Full files `FY{YYYY}_All_Contracts_Full_{YYYYMMDD}.zip` exist for FY2007 onward; nothing before FY2007.
  FY2024-2026 were being regenerated on Dec 18 (only the change file was listed).
- Full files have 297 columns. The copy keeps all of them.
- Change file `FY(All)_All_Contracts_Delta_{YYYYMMDD}.zip` (Dec 16: 1.19 GB zip, 8.2 GB CSV,
  3,671,500 rows, 299 columns). Two extra leading columns: `correction_delete_ind` (`D` = delete,
  27,296 rows; blank = new or corrected) and `agency_id`. Row modified dates span 2001-2026, so the file
  appears to hold everything changed since the last full-file generation, not one day. To confirm by
  comparing two consecutive change files.
- Descriptions contain quoted line breaks: read the CSVs single-threaded. Never skip bad rows.
- Download speed from files.usaspending.gov is about 2.6 MB/s.

## Matching USAspending (from its public source, usaspending-api)

- Keyword search on awards (`filters.keywords` in spending_by_award / _count): each keyword matches when it
  is a prefix of the PIID, or a phrase whose last word may be partial (Elasticsearch `phrase_prefix`) in any
  of the award index's fields: recipient name, NAICS description, PSC description, PSC code, the award
  description, recipient and parent UEI/DUNS. Modification (transaction) descriptions are not in the award
  index; the copy's `tx_descriptions` column serves the transaction-level searches only (matching it in award
  search returned awards live does not, 2026-12-19). Several keywords are OR'd.
- Award time window with no `date_type`: the award's latest action date >= start and its signing date <= end
  (`AwardSearchTimePeriod`: `action_date` gte, `date_signed` lte); checked against live with PIID lookups.
- No time window at all: live's search indexes hold only awards whose latest action is on or after 2007-10-01 and
  transactions dated on or after it, so award search, counts, transaction search and categories read the same
  (`SEARCH_START`); the contract files start a year earlier (VA NAICS 325412 with no window: copy 99,980 contracts
  before, live and now 76,680).
- Recipient text on contracts (`recipient_search_text`): live's rule, as the assistance copy applies it (the
  upper-cased text anywhere in the name; a one-word id-like term also as a prefix of the UEI/DUNS fields). Award
  answers match the recipient name and the raw parent name (`recipient_parent_name_raw`, the award's latest row);
  transaction answers match each transaction's own recipient and parent names. Quoted text, and a short id-like
  term that reaches a recipient only through an id, pass. The keyword index's word-prefix match on the recipient
  name alone missed MOSAIC ATM for "saic" (FY2025: copy 8 contracts, live 52) and Booz Allen's subsidiaries.
  Award answers find the matching awards through the hot file's distinct names (`rcp_name`, under a million) and
  their awards by name id (`rcp_award`), not a scan of every award's two names (77M rows, 3-6 s); `rcp_id` (the
  distinct UEI/DUNS values) tells at once whether an id-like term starts any id. A hot file built before those
  tables falls back to the scan. Award searches and counts with recipient text go live after 3 s
  (`USASPENDING_COPY_RCP_TEXT_SECONDS`).
- Award amounts: an award's obligation and option values are the sums of its transactions
  (`federal_action_obligation`, `base_and_exercised_options_value`, `base_and_all_options_value`), as
  USAspending computes them. The bulk files' award-level columns (`total_dollars_obligated`,
  `current_total_value_of_award`, `potential_total_value_of_award`) on the latest row can be stale
  (N6523623F3039: 155.5M in the file, 133.8M live and summed). The copy stores the obligation sum per award
  (`award_sum_obligation`) and sums options from `tx` per award when asked (one indexed lookup each).
  Live's own award search index can trail its award record (W52P1J20C0005 on 2026-12-19: search 922.96M,
  award detail 919.76M); the copy follows the award record.
- Recipient tools (search_recipients, autocomplete_recipient, get_recipient_profile, get_recipient_children) pass
  by design (reason `recipient_names_from_sam`). How live builds them (usaspending-api `recipient/` views and
  `restock_recipient_lookup.sql` / `restock_recipient_profile.sql`; from the public source, not checked line by
  line against today's master):
  - Id: `MD5(UPPER('uei-' || uei))`, else `'duns-' || duns`, else `'name-' || name`, as a UUID, plus the level:
    `-P` for a UEI that is some recipient's ultimate parent, `-C` for a recipient with a parent, `-R` without one
    (one recipient can have both C and R rows). The copy computes these exactly (`_recipient_hash`).
  - Name, parent, address, business types: `rpt.recipient_lookup` takes SAM's record first (legal business name,
    upper-cased; SAM's ultimate parent UEI and name; SAM's address and business type codes; any registration,
    current or expired), and the latest FPDS / FABS transaction's values only for a UEI SAM never had. Alternate
    names are every other name seen. The copy has each transaction's own name, parent, address and business flags
    (FPDS fills them from SAM on the action date), so its latest name differs from live whenever the firm's SAM
    record changed after its last action here, or its last action was a grant.
  - Amounts: search_recipients reads `rpt.recipient_profile`: `last_12_months` and `last_12_contracts` /
    `_grants` / `_direct_payments` / `_loans` / `_other`, sums of `generated_pragmatic_obligation` (contracts:
    `federal_action_obligation`; loans: `original_loan_subsidy_cost`) for action dates in the year before the
    nightly restock ran (its clock, not the data date), every award type for "all" (the copy has contracts, plus
    grants and the rest only with the assistance copy). `award_type` keeps rows whose `award_types` (every
    category the recipient ever had, FY2001 on; the copy starts at FY2007) includes it; a few placeholder names
    (MULTIPLE RECIPIENTS, REDACTED DUE TO PII, ...) are left out; ties on amount have no tie-breaker. The profile's
    totals (`total_transaction_amount`, `total_transactions`, loan face value) come from the transaction index for
    `year`: latest (trailing 12 months), all (FY2008 on) or a fiscal year. Children are the C rows whose SAM parent
    is the UEI, each with the year's amount and the lookup's state.
  - Autocomplete: an Elasticsearch index of profile rows (P, C and R count separately; ngram, any substring; UEI
    and DUNS too), names ranked by row count.
  What would make them exact: USAspending's own `rpt.recipient_lookup` and `rpt.recipient_profile`, which no
  award download carries. Their only public source is USAspending's monthly database download (the full Postgres
  dump on files.usaspending.gov, `database_download/`; `pg_restore -t` can take just those tables), still a
  month behind live's nightly restock. SAM's own entity extract is the upstream of the names, but not reachable
  from the copy and would not reproduce USAspending's precedence and history. Not built.
  `USASPENDING_COPY_INEXACT=recipients` answers all four from contract transactions for side-by-side checks only
  (`compare_live.py`): search and autocomplete as before; profile (latest transaction's name, parent, address and
  business flags; other names as alternate names; contract obligations and transaction count for `year`) and
  children (transactions whose parent UEI / DUNS is the id, grouped by recipient, by count) for recipients with a
  contract action in the last 12 months.
- Transaction-level keywords (spending_by_transaction, spending_by_category) match each transaction on
  its own fields, not its award's: the award's name and code fields match every transaction of it, the
  transaction description (stemmed singular, Lucene `minimal_english`) only the transactions that say
  so; the award description is not a field. spending_by_transaction (`keyword_search` upstream) also
  reads agency, parent recipient, place and award type names and exact code terms: name matches add
  every transaction of those awards, award type names and code-like terms are passed on. spending_by_category
  with keywords passes for every category (`category_keywords`): PSC and NAICS rows differed from live's on
  2026-12-20, because the copy matches an award's latest PSC, NAICS and recipient text and brings in all its
  transactions, where live matches each transaction on its own fields.
- spending_by_category naics names each row and gives its `year_retired` from `naics.json` (live reads both from
  its NAICS table; null for current codes). A code missing from `naics.json` passes (`category_naics_unknown_code`).
- `awarding_agency_id` / `agency_slug` in search results are the top-tier agency's id and slug from
  `/api/v2/references/toptier_agencies/` (VA 561, GSA 614, DoD 1173). Sub-agency ids come from the
  agency autocomplete.
- spending_by_category awarding_subagency / funding_subagency (contracts). Live (`spending_by_agency_types.py`)
  groups transactions on the sub-tier code and names each row from its agency tables: `id` (the sub-tier's agency
  id), `code` (the sub-tier abbreviation: USN, DLA, FEMA), `name`, `agency_id` (the top-tier agency's own table id:
  DoD 126, VA 37, not the 1173 / 561 above), `agency_abbreviation`, `agency_name`, `agency_slug`, `subagency_slug`
  (Django `slugify` of the two names), ordered on the amount alone. The copy groups on the same code and takes the
  fields from `agencies.json`: `ref_snapshot.py` keeps each top tier's table id (`toptier_agency_id`, from
  `bulk_download/list_agencies` without an agency: two requests) and checks DoD 126 and VA 37
  (`toptier_ids_verified`). Passes: no such file, or the check missing or failed (`no_subagency_reference`, so older
  files fail closed); a code with no single agency row, whose name has another known code in its top tier (live's
  autocomplete rows merge same-named sub-tiers of a top tier, so id and abbreviation are not proven) or whose top
  tier has no table id
  (`category_subagency_unknown_code`; `category_subagency_shared_name` when the code's name has several codes in
  its top tier: FAS 4730 / 4732 / 4735, USDA OCFO, FERC and IMLS on 2026-12-20, so NAICS 541512 FY2026, where FAS
  is the largest row, passes); transactions whose sub-tier name or top-tier code differ from the reference's
  (`category_subagency_names`); equal amounts in the page or at either edge (`category_subagency_ties`; live has no
  tie-breaker). Assistance still passes them (every type together is answered contracts-only, said in messages).
  Before 2026-12-20 the copy grouped on the name and returned `code` null with no ids or slugs. `compare_live.py`
  asks five sub-agency questions (one with keywords) and compares every field of each category row.
  Sub-tier codes come from the agency-office autocompletes, kept per top tier (`subtier_codes_by_toptier`) and
  attached to a row only when its top tier gives its name one code with the row's abbreviation. Live's answer to a
  top-tier name lists every office of that top tier (DoD's, about 4 MB, was cut off on every try) but only one of
  its sub-tiers (upstream keys its "already added" check on `"".join(subtier_result)`, the dict's keys, the same for
  every sub-tier), so every sub-tier still without a code is asked by its own name, and DoD only by sub-tier name.
  Before 2026-12-20 only DoD was: 173 of 561 rows had a code ("173 of 173 named" counted only the codes known), and
  FAS, CMS, FEMA, FAA and other big sub-tiers passed (`category_subagency_unknown_code`). `snapshot.json`
  `subtier_code_coverage` (and the log) gives how many codes the copy can name and why the others are not named
  (codes the autocompletes gave that no agency row carries count as known: "502 of 502" on 2026-12-20 left out FAS's
  three codes and the other shared names);
  `counts.agencies_with_subtier_code` against `counts.agencies` shows how many rows have none.
- No bulk source has USAspending's internal numeric ids (`internal_id`, award `id`, IDV children's
  `award_id`, `last_record_unique_id`). Copy answers return them as null; a numeric id as input passes
  through.
- Subaward totals: `POST /api/v2/bulk_download/awards/` with `sub_award_types: ["procurement"]`.
  File C award totals: `POST /api/v2/download/accounts/` with `submission_types: ["award_financial"]`
  ("Account Breakdown by Award"). Both are generated on request and take a long time.

## Reference tools (from `ref/`, written by `ref_snapshot.py`)

Source: usaspending-api `references/v2/views/autocomplete.py`, `toptier_agencies.py`,
`filter_tree/psc_filter_tree.py`, `mv_agency_autocomplete.json` (master, 2026-12-17). icontains is Postgres
`UPPER(x) LIKE UPPER('%text%')`; non-ASCII search text passes; a limit outside 1-500 passes (live rejects it).

- autocomplete_psc: live (`PSCAutocompleteViewSet`) returns the code alone when the text has 4 characters and is
  a PSC code; otherwise `description__icontains` over the whole `psc` table (1- to 4-character rows, expired codes
  too; no date filter), `[:limit]`, with no ORDER BY. The model has no Meta ordering, so rows come in the table's
  own order, which `load_psc`'s bulk insert and later row saves (embedding generation) leave unproven: it is learned
  from live's answers, as for CFDA. `psc.json` holds the filter tree (`rows`; it hides 1- and 3-character rows and
  lists R&D codes ending in 0 under their first three characters, `AC1` = row `AC10`) and `table`: every row found,
  the group counts that prove it complete, the order edges, and live's answers to the sweep's texts
  (`ref_answers.psc_answer` has the rules). The copy answers: a code in the tree or table; any text live answered
  in the sweep (the 30-minute speed check's 21 PSC words and `cyber`), from that answer cut at the limit; and, when
  the table is complete, any other text whose rows' order the edges prove (`order_unknown` otherwise). Passes:
  `psc_table_incomplete`, `psc_code_unproven` (a 4-character text not in an incomplete group), `psc_table_old`
  (over `USASPENDING_COPY_PSC_MAX_HOURS`, 192), `psc_table_unverified`; an older `psc.json` (a bare list) answers
  codes only (`psc_description_search`).
  Completeness: each top-level group's `count` (`get_count`) is the number of distinct 4-character prefixes of the
  codes matching `^[A]`, `^[B-Z]` or `^\d\d`; codes are at most 4 characters, so it is the group's row count, hidden
  rows included. Accepted risk: a code fitting none of the three patterns (a single digit, a digit then a letter)
  is counted nowhere; PSC Manual codes never take those forms.
- autocomplete_naics: digits match inside six-digit codes, other text inside descriptions (never both). No ORDER
  BY upstream, so live fixes neither the row order nor, when more rows match than the limit, which rows it keeps
  (its answers have come back in code order with retired codes in place:
  `servers/usaspending-gov-mcp/tests/fixtures/naics_current_retired_1021.json`, "construction", "5417"). The copy
  answers only when every match fits within the limit, in code order from `naics.json`; more matches than the
  limit pass (`naics_cut`). The tool asks for 500 rows (it drops retired codes itself), so nearly every search
  fits. `compare_live.py` compares these answers as sets of rows, every field.
- autocomplete_awarding_agency (and funding): `AgencyAutocompleteMatview` rows cited as awarding (funding)
  agencies, sub-agency name or abbreviation containing the text, ordered FEMA last, top tiers first, then
  `UPPER(toptier_name)`, `UPPER(subtier_name)`. From `agencies.json` only when it says `complete: true` for that
  kind: `ref_snapshot.py` sweeps both autocompletes with every letter and digit, asking longer texts while a page
  is full (500 rows), so every row of the view is found and `seen_as` is exactly its awarding / funding flags.
  Names whose order could depend on the database collation (a first difference at a space or punctuation mark)
  pass. The funding autocomplete is the same view and query with `has_funding_data` in place of
  `has_awarding_data` (`FundingAgencyAutocompleteViewSet`), so the copy answers it the same way from the funding
  sweep; `compare_live.py` asks it the awarding questions (`--only autocomplete_funding_agency`).
- list_toptier_agencies: budget figures come from agency submissions (File A / GTAS), in no award file.
  `ref/toptier_agencies_api.json` holds live's own answer to the tool's request and when it was fetched; the copy
  returns it while it is under `USASPENDING_COPY_TOPTIER_MAX_HOURS` (24) old. Live changes it when a submission
  window is revealed, so the file must be refreshed daily (`ref_snapshot.py --only toptier`, one request).

- autocomplete_cfda: live's rule (usaspending-api `CFDAAutocompleteViewSet`): text that is digits once its dots are
  removed matches inside `program_number`; any other text inside `program_title` or `popular_name`; rows
  `program_number`, `program_title`, `popular_name`; no ORDER BY. Source: live's own answers, saved by
  `ref_snapshot.py --only cfda` into `ref/cfda.json`. Chosen over `/api/v2/references/cfda/totals/` (Grants.gov
  opportunity counts per program, no titles or popular names) and over SAM.gov's Assistance Listings CSV
  (USAspending loads its CFDA table from SAM's listings, but on its own schedule and with its own cleanup, and the
  table's row order, which live returns, is in no file): the autocomplete's own rows match live by definition.
  Live caps each answer below the 500 rows asked (seen on the origin server 2026-12-20: every single digit came
  back short of 500 though each matches most of the rows), so the sweep first asks the ten digits and takes their
  common page size as the cap (`page_cap`). It then asks every program-number prefix `00.` to `99.`, and each next
  digit while an answer is a full page. Program numbers can have letters after the dot (93.AA1, 93.AR1, 93.CN1,
  93.SR0 on 2026-12-20), and a full text cannot be deepened with a letter: live reads any text with a letter as
  a title search (`replace(".", "").isnumeric()`), so `93.A` lists titles containing "93.A", not numbers. The
  full texts are therefore open regions (`open_nodes`; their lengths in `full_answers`). Each letter is asked
  once more: order evidence across agencies, rows of the open regions, and a check that no row lies outside every
  region (a row of the normal NN. shape outside the regions makes the file incomplete, named in the gaps). Odd
  numbers a title probe finds (`null.001`, "Intelligence Community Centers for Academic Excellence", on
  2026-12-20) cannot be listed by any number search: they are kept as known odd rows (`odd_rows`) and do not block
  verification. The copy then passes, rather than guess:
  - any text whose matches include an odd row (`cfda_odd_row`): a number text inside its number (`.001`, `001`)
    or a title text in its title or popular name (`intelligence`, `ic cae`). `null` itself is a title search
    under live's rule and matches neither, so it is answered like any other title text;
  - a program-number text that could match a row in an open region (`cfda_numbers_incomplete`): the text lies
    inside the full text (`93`, `3.`) or is a digit run short enough to follow the letter (`1`, `01`);
    `93.778` or `10.555` answer;
  - every title search while any region is open (`cfda_titles_incomplete`);
  - any text with as many known matches as the cap (`cfda_cap_page`): live's own cut at its cap is not proven,
    and on 2026-12-20 the one saved live answer that differed from the copy was `10.`, a full page the copy had
    cut at the digits' page size.
  `--cfda-titles` closes the open regions with a deep title sweep: each letter whose answer is a full page is asked
  again with each next character (letters, digits, punctuation and every character seen in a title), until no page
  is full; every row's title has a first letter, so every row is found. Its cost depends on how many title texts
  fill a page and has not been measured: likely thousands of requests (estimate 2,000-8,000, one to four and a
  half hours at the 2 s pace). Bound it with `--max-requests`; a stopped sweep still writes the number snapshot and
  a same-day rerun with `--cfda-titles --cfda-resume` continues. The run logs how many adjacent rows' order it
  proved and whether every answer was in program-number order.
- autocomplete_glossary: live's rule (`GlossaryAutocompleteViewSet`): `term` containing the text. Answer
  `{"search_text", "results", "count", "matched_terms"}`: `matched_terms` are the matching rows in table order (no
  ORDER BY), cut at the limit; `results` are all matching terms sorted by term, then cut at the limit, so usually
  not the names of `matched_terms` (seen on the origin server 2026-12-20: "a", limit 10); `count` is the number of
  `results`. The sort is the database's collation, which no answer names: the copy answers only when byte order,
  case-insensitive order and case-insensitive order ignoring spaces and punctuation give the same first `limit`
  terms (and every term is ASCII); otherwise it passes (`term_order_collation`).
  Source: `ref_snapshot.py --only glossary` (about 40 requests): live's whole glossary from
  `/api/v2/references/glossary/` (every page, for completeness) and the glossary autocomplete's answer for every
  letter and digit (its rows are what the copy returns).
- Order without an ORDER BY: live returns rows in its table's order, which no response shows whole. Within one live
  answer consecutive rows are in table order, so each saved answer gives order edges; the snapshot keeps its rows
  in one order that fits every edge, and the edges (`ref_answers.py`). An answer with two or more rows is given
  only when each consecutive pair is ordered by a chain of edges; otherwise it passes (`order_unknown`).
- Self-check: before writing either file, `ref_snapshot.py` recomputes every saved live answer with
  `ref_answers.py` and compares whole answers. A file with any difference, a sweep that missed rows, or answers
  that fit no single order is written with `verified: false` and the copy passes every call of that tool; the run
  exits 2 and `snapshot.json` lists the texts that differed. This catches a wrong guess about live's match rule,
  response shape or ordering before anything is answered.
- Freshness: the CFDA table may be reloaded by USAspending's nightly jobs, which can change its order, so
  `usaspending-ref-cfda.timer` runs daily: within 7 days of the last full sweep it re-asks the single digits and
  about 10 other saved texts (about 20 requests) and moves `checked_at` on when every answer is unchanged; any
  change, a week, or no verified file means a full sweep (about 136 requests plus 10 for each number text that
  fills a page: 156 on 2026-12-20, five minutes at the 2 s pace; the daily unit never runs the title sweep). A
  full sweep never reuses that day's cached answers unless `--cfda-resume` (to finish a run stopped by a 403).
  The copy answers while `checked_at` is under `USASPENDING_COPY_CFDA_MAX_HOURS` (30) old. The glossary changes rarely:
  `usaspending-ref-glossary.timer` refreshes it weekly, answered while under `USASPENDING_COPY_GLOSSARY_MAX_HOURS`
  (192) old.

Expected speed: in-memory lists of about 3,000 PSC nodes, 2,000 NAICS codes and 1,000 agencies, built once per
file change; a few milliseconds per call. No hot rebuild.

PSC: `--only psc`, weekly (no timer yet: one like `usaspending-ref-glossary` with `--only psc` is needed, or the
table ages past 192 hours and description searches pass). The tree takes 34 requests: the top level, Service whole,
R&D and its 21 two-character groups, and the Product group by ten whole-tree searches (`?depth=-1&filter=0` .. `9`;
the group's own answer is empty below it, because `tier_1_search` keeps only codes equal to a child's id minus its
last character, which no 2-digit group is). Then 22 autocomplete searches (500 rows each) for the sweep's texts,
then, while R&D's count is not matched, searches for its "A" and 3-character rows (each 2-character group's
description, then per 3-character group the start its first two codes share, its A??0 row's text and its first
code's text up to the last separator, then "RESEARCH AND DEVELOPMENT"), stopping when it is: 56 requests, plus at
most about 300 (about 80 in a test on the live tree's rows with assumed texts for the hidden ones). Check
`snapshot.json` `counts.psc_table_rows`, the psc `known_fact_checks` entry (groups `known/count`) and `gaps`.

    python3 -I ref_snapshot.py --out "$REF" --only psc        ($REF: the copy's ref folder, as for glossary)

Getting the files onto the Origin (none of this has been run yet): promote the finished `psc.json`; run
`ref_snapshot.py --only toptier,agencies` once in a quiet window (the sweep is an estimated 1,000-2,000 requests at
the 2 s pace); then `--only toptier` daily. CFDA and glossary, once by hand in a quiet window, then by their timers:

    python3 -I ref_snapshot.py --out /var/lib/usaspending-copy/ref --only glossary
    python3 -I ref_snapshot.py --out /var/lib/usaspending-copy/ref --only cfda --cfda-full

Check `snapshot.json`: status `complete` and both `known_fact_checks` ok (`verified`). Then
`compare_live.py --only autocomplete_cfda,autocomplete_glossary` before adding the tools.

The sub-agency categories need an agencies run from 2026-12-20 on (`--only toptier,agencies`); with the earlier
run's `_cache` kept, a rerun asks only what is new: the top-tier list, the DoD sub-tier names on the awarding office
autocomplete, the funding office autocomplete for top tiers with funding-only sub-tiers, and the few sub_agency
pages that the old per-agency `list_agencies` call used to skip (an estimated 100-250 requests). Then check
`agencies.json` `toptier_ids_verified`, `snapshot.json` `counts.subtier_codes_named`, and run
`compare_live.py --only spending_by_category`.

Shared-name sub-tier codes. Where one name has several codes in its top tier (FAS 4730 / 4732 / 4735; 21 codes under
10 names in the 2026-12-20 snapshot), live's agency autocomplete merges them into one row with no code, so the sweep
cannot say which agency id and abbreviation each code has, and their category rows pass
(`category_subagency_shared_name`). Live keeps them apart (`Agency.subtier_agency` is one-to-one), and award detail
shows the same agency row the category does. So `ref_snapshot.py` picks one recent award per such code from the copy
(the awards table's latest awarding sub-tier code; nothing asked live), asks `/api/v2/awards/{id}/` once per code
(cached in `_cache`), and records `awarding_agency.id` and the sub-tier name and abbreviation in `agencies.json`
`shared_name_codes` when the answer shows that code under the expected top tier and name; `shared_name_unproven` says
why for the rest (no award in the copy, another code in the answer, two codes with one id). With the agencies run, or
alone on the existing file:

    python3 -I ref_snapshot.py --out /var/lib/usaspending-copy/ref --only shared_codes \
        --copy-container mcp-origin-usaspending-copy-1          (about 21 requests; --copy-db FILE in the image,
                                                                 or --shared-code-awards picks.json)

`snapshot.json` `counts.subtier_codes_proven_shared_name` counts them. server.py `_subagency_names` names a code from
its proof when it holds up (`ref_answers.shared_name_proofs`): the name has two or more codes in its top tier, this
one among them, and no agency row of its own; the names are present; the id is an integer no other proof, named
code or coded row uses, and a known row with that id has no other code and the same top tier and name; the top-tier
table id equals the verified one. Otherwise the code still passes (`category_subagency_shared_name`).
`subtier_coverage` counts usable proofs as named.

## Passes by design (contracts copy)

- Awards re-reported under a new agency code. FPDS replaces every record of the award (USAID to State, 7200 to 1900,
  2026-12-18 and 12-21; Commerce contracting offices, 1323 to 1301, 2026-11-06) and the daily changes carry the new
  records with no deletion of the old ones. `load.py apply` moves an old award from `tx` to `tx_superseded` once every
  one of its transactions has a newer twin under one other award key (`_set_aside_superseded`; 1,087 awards, 4,713
  transactions, $16.5B on 2026-12-24). USAspending still lists some of the replaced Commerce awards next to the new
  ones, so its totals can count them twice; FPDS has only the new ones.
- FPDS deletions between full files. The daily changes carry new and changed transactions only; deletions arrive
  with the next full file or monthly Delta file. When an agency re-reports a contract, FPDS deletes its
  transactions and enters them again under new transaction numbers, so for a while the copy holds both
  (compare_live 2026-12-20: USN FY2026 +$156.4M, N0001923F2625 re-reported on 2026-12-17/18; the FPDS feed and live
  hold only the new records). The trace: an (award, modification) with a record first reported (`initial_report_date`)
  after the base's oldest source file less 7 days, beside one first reported more than 7 days earlier. Such awards
  (4 on 2026-12-20) are found once per base in the background (about 12-14 s, their transactions' filter and text
  columns kept in memory) and every answer that could read one passes (`pending_fpds_deletes`). Transaction answers
  (spending_by_category, spending_over_time, spending_by_transaction) pass when one of the award's transactions
  meets the answer's full filter: award types, keywords (the transaction search's own matching) and recipient text
  included. Keywords and recipient text match through the award's text, which is its latest transaction's and may
  be another of its transactions once the deletes arrive, so they match when any of its transactions' text would.
  Award search and award counts try each of the award's transactions as the award row, with the filters on its
  sums (award amounts, a signing-date window) left out: those sums are not known until the deletes arrive. A
  contract-number count is answered (the PIID and award/IDV flag are on every transaction). The award's
  transactions, detail, and its parent IDV's amounts, children and activity pass by award key. The copy does not
  drop the older records and answer: FPDS deleted N0001923F2625's P00006 on as well, which were not entered again,
  so which records are gone is not known until the deletion list arrives. No dated source file in base.json, or no
  `initial_report_date` column: those answers pass (`no_rekey_check`). More than 200 such awards: they all pass;
  more than 20,000 of their transactions: answers that need the kept columns pass.
- Awards begun before the copy. The contract files start at FY2007 (2006-10-01); USAspending's award records go
  back to FY2001. An award whose earliest transaction in the copy is not its base (`award_has_base` false: 441k of
  77M awards on 2026-12-21) holds only part of its history, so its Award Amount, start date, first action and
  transaction list are short (2026-12-21 sweep: DTFT6004D00013, begun 2004, live $21.7M, the copy $0.00; NAS902007,
  9 of its 49 transactions). Live's default award window (latest action on or after the start, signed on or before
  the end) counts such an award whenever its latest action reaches the window (its real signing is before FY2007),
  while the copy's first action may fall after the window's end: an old contract's closeout modification years
  later is enough. So: award search passes when such an award could match (the window reduced to its start, award
  amounts left out); award counts pass when one matches that reduced window but not the copy's own, or could match
  an award amount filter; its transactions, award detail, and its parent IDV's children, activity and amounts pass
  (`award_history_before_copy`). The exact answer needs each award's pre-FY2007 total and signing date (USAspending's
  database dump has them). An award whose base row sits in the copy dated before FY2007 (a stray row re-exported
  later; 17 awards on 2026-12-21) is short the same way: it holds the base and later actions but none in between
  (second-round sweep 2026-12-21: 223034416, base 2003, the copy $11,108.67 and 2 transactions, live $131,839.81 and
  3), so an award counts as short when its first action is before FY2007 too. A count or search with a signing-date window
  (`date_signed`, `new_awards_only`) passes when such an award's first action in the copy is on or after the window's
  start: its real signing is earlier and unknown (Coast Guard NAICS 334511 signed in FY2025: the copy 256, live 208).
  An IDV begun before the copy (or with a child IDV that was) misses the orders placed before FY2007 that never had
  a later action, which live lists: its children, grandchildren, activity and amounts pass
  (`idv_history_before_copy`; ING05WRCN0500: the copy 10 child awards, live 15).
- IDV amounts (`get_idv_amounts`): live adds the children's and grandchildren's File C account obligations and
  outlays and their award outlays; the contract files carry none, and a null reads as "none reported" (2026-12-21:
  47QSWA18D008Q child account obligations live $258.9M, the copy null). It passes (`idv_amounts_file_c`) until the
  copy fills them from the File C copy; `USASPENDING_COPY_INEXACT=idv_amounts` answers with them null.
- Late USAspending loads. A transaction USAspending loads long after FPDS last modified it (MCP Computer Products
  orders H9240326FE026 and FE049 under USSOCOM, FPDS last modified 2026-10-26, live internal ids ~190M against
  ~140M for orders loaded on time) is in no daily export: the last-modified window has passed and the DoD window
  covers action dates about 90 days back. The copy cannot see it until the next full file (USSOCOM FY2026 -$2.9M on
  2026-12-20); nothing in the copy marks it.

- Award detail (`get_award_detail`): assistance awards always go to live (`cfda_info` and the funding opportunity
  are in no award file). Contracts and IDVs are answered by `award_detail.py` once both the File C copy and the
  subaward copy are on (until then: `award_detail_needs_file_c_and_subawards`, `_file_c` or `_subawards`), field by
  field as `construct_contract_response` / `construct_idv_response` build them:
  - from the award's transactions in live's own order (action date, modification number, transaction key; the
    latest for type, agencies, recipient, places, contract data and end dates, the earliest for `date_signed`,
    `description` and the start date): sums for `total_obligation`, `base_exercised_options` and
    `base_and_all_options` (IDVs too); officers from the latest transaction that names them; `type` /
    `type_description` / `category` as `load_transactions_in_delta.py` derives them (IDV_B_* from the IDC type);
  - `business_categories`: `get_business_categories_fpds` run on the latest transaction's FPDS flags (all 85 are in
    the bulk file), named in slug order;
  - agencies from the reference agency table by sub-tier code, `has_agency_page` and slugs from the agencies in the
    File C snapshot's publish dates (live's `vw_published_dabs_toptier_agency`); the parent IDV from the copy
    (`CONT_IDV_{parent PIID}_{parent agency}`);
  - `recipient_hash` (UEI, or name only) and `parent_recipient_hash` (parent UEI with a parent name) as
    `obtain_recipient_uri` builds them; FPDS's own recipient names (`recipient_name_raw`); places with the county
    code, district and ZIP split the way the broker and the bulk files derive them;
  - PSC and NAICS parents from `ref/psc.json` / `ref/naics.json`, used only where the tree's own counts prove it
    lists every code of the group; R&D parents ("A", the 3-character row) from `psc.json` `table` once R&D's count
    is matched;
  - File C account sums (`filec.account_details`) and subaward totals (`subawards.detail_fields`).
  It passes with a reason naming the part it cannot prove: `tx_order_unproven` (same-day ties collation could
  reorder), `award_description_differs`, `recipient_duns_only` (live may hash a UEI it looked up),
  `recipient_lookup_unproven`, `recipient_name_not_ascii`, `parent_recipient_duns_only`,
  `parent_recipient_lookup_unproven`, `recipient_zip_form` / `pop_zip_form` (a ZIP the broker would not split, or
  outside the US), `*_county_unproven`, `*_cd_form` / `*_cd_unproven`, `pop_state_derived`, `agency_unknown_code`,
  `no_subagency_reference`, `parent_idv_not_in_copy`, `parent_idv_unproven`, `parent_agency_unknown_code`,
  `psc_research_parents` (R&D codes while `psc.json` `table` has not matched R&D's count), `psc_reference_incomplete`
  (on 2026-12-20 the snapshot's Product group listed none of its 773 rows: product PSCs pass until `--only psc` is
  rerun with the fixed fetch),
  `naics_reference_incomplete`, `award_before_copy`, `award_too_many_transactions`, plus File C's and the subaward
  copy's own reasons. Not provable from any file and accepted: `address_line3` (null in the copy), city names
  trimmed by the bulk export, `number_of_offers_received` printed as text, the potential end date's time part.
  `USASPENDING_COPY_INEXACT=award_detail` answers anyway with each unproven part null or approximated (side-by-side
  checks only). The hot copy's `award_display` holds every column it reads once rebuilt with `build_hot.py`; before
  that, reads go to the awards and tx tables.
- spending_by_transaction sorts its index on the one requested field with no tie-breaker (Elasticsearch keeps its
  own document order for ties), so tied rows come back in no fixed order. Which rows are on the page is still fixed
  unless a tie crosses a page edge: the copy reads one row before and one after the page and passes when the row
  before ties the page's first row or the row after ties its last (`sort_ties_at_edge`). Ties inside the page are
  answered in the copy's order (transaction key), and the whole result on one page always answers. A cut page
  sorted on text (PIID, modification, names) passes (`tx_text_sort_cut`: collation could pick other rows); pages
  reaching past 10,000 rows pass (`tx_past_window`). The tool's default sort, Action Date, usually ties at the edge
  of a cut page; narrow searches that fit one page, and Transaction Amount, answer. `compare_live.py` compares
  these answers as sets of rows, every field. Keyword searches stop at 3 s
  (`USASPENDING_COPY_PATH_SECONDS`), then live answers and the hosted server remembers the request as slow.

## Layout

    copy-data/                     (mounted read-only into the query service)
      base-YYYYMMDD/copy.duckdb    tx (all transactions), awards (latest transaction + totals)
      base-YYYYMMDD/fts.sqlite     keyword index, one row per award
      overlay-YYYYMMDD.*           changes since the base, plus tombstones for replaced/deleted rows
      manifest.json                names the live base and overlay; replaced in one step
      DISABLED                     kill switch: every call passes through
      ref/                         reference snapshots (ref_snapshot.py): toptier_agencies.json, psc.json,
                                   naics.json, agencies.json, toptier_agencies_api.json, cfda.json,
                                   glossary.json (cfda_answers.json and glossary_answers.json are live's saved
                                   answers, for the snapshot's own checks); reread when they change

`load.py base` builds a new base folder from the full files; it never changes a live one.

FY2023 test build (one year, 3 threads, 4 GB): 6,693,910 transactions and 5,923,153 awards, totaling
$760,331,314,067.09, which matches USAspending's published FY2023 figures. Sizes: 7.32 GB DuckDB (all
columns, transactions + awards + indexes) and 2.62 GB keyword index, so roughly 200 GB for FY2007 onward.
Time: 288 s. A PIID lookup takes 3 ms; keyword matches take under 1 ms.

## Nightly refresh and derived files

`sync.py` (unit `usaspending-copy-sync`, daily) makes a new base folder every run (live base + changed records,
`load.py apply`). Each run fetches two exports:

- every contract transaction with `last_modified_date` from the day the last good run covered
  (`changes_through` in `manifest.json`) minus 5 days (USAspending loads a day's changes over more than one night;
  the newest day of an export is often partial), so a failed run or days offline leave no gap. A gap
  over `--max-gap-days` (30) is refused: `ALERT`, exit 4, nothing changes, the copy goes stale and passes
  through. Fetch it anyway with `sync.py --since YYYY-MM-DD`, or rebuild from full files.
- Department of Defense transactions by `action_date`, 84-96 days before each day the first export covers.
  DoD actions reach USAspending about 90 days after signing with their original `last_modified_date`
  (measured on the 2026-12-18 base: DoD rows stop at action week 2026-09-14; their `last_modified_date` is a
  median 20 days after the action), so the first export alone never sees them.

An export with 0 rows, or fewer than `--min-rows-per-day` (300) per day of the changed-records window (the
smallest week seen averaged ~7,100 a day), is treated as broken: `ALERT`, exit 6, nothing applied.

`data_date` and `changes_through` advance only when both exports are applied and the new base is live, and never
past the day `GET /api/v2/awards/last_updated/` names (USAspending's own last load). A run
first removes what a failed run left (`base-*.tmp`, `scratch/`, partial downloads, builder temp folders, and
unpromoted bases except the newest). Builders and apply run with `--init`, a memory cap with no swap (apply and
hot build 5 GB with DuckDB at 3 GB, slim 2 GB) and a label the unit's `ExecStopPost` uses to kill leftovers. The query service also reads two derived files per base from the fast internal disk
(`/var/lib/usaspending-copy-hot/<base>/`, mounted as `/hot`), and uses each only when its metadata names the
live base:

- `fts-slim.sqlite` (`build_slim_fts.py`): contentless copy of the keyword index; about 40 min.
- `hot.duckdb` (`build_hot.py`): side tables for transactions, IDV children, recipients, autocompletes,
  award display and the keyword transaction search (`tx_kw`, `tx_names`: about 7.5 GB and 10 min of the
  build), recipient text on award answers (`rcp_name`, `rcp_award`, `rcp_id`: about 0.4 GB and under a minute);
  about 40 min at 5 GB / 2 CPUs (its `hot_tx_award` index does not fit and is skipped).

Since every run makes a new base, both are rebuilt every run, and the new base goes live only after both are
built and checked (slim: rows == base.json awards and identical rowids on 20 sample queries against the full
index; hot: meta.base, row counts against the source, hash probe, 12-month recipient window ends on the data
date, `tx_kw` present with one row per transaction and every award rowid filled in). If either fails, or the fast disk lacks the space (40 GB, or 1.15x the live files), the old base stays
live with its fast files, the run logs `ALERT` lines and exits 2. The copy keeps answering from the old base
until its data date is more than `USASPENDING_COPY_MAX_AGE_DAYS` (3) old, then passes calls through.

Before a build, derived folders of bases other than the live one and the one being built are deleted; after
a swap the previous base's folder is kept (one-step rollback). There are no overlays: nothing changes a live
base's data between builds, so nothing goes stale except the data date, which the service already checks.

    sync.py --check                       read-only: are the live base's derived files present and valid
    sync.py --promote BASE [--data-date D] [--changes-through D]
                                          build/check derived files for an existing base, then make it live
                                          (a hand-built full rebuild, or a base whose derived build failed)

Rollback: point `manifest.json` back at the previous base (still on disk with its derived folder), or put
back the previous `sync.py` (the copy then serves a new base from the slow disk until derived files exist).

## Deletions (`sync.py --apply-deletes`, off by default)

The custom exports carry no delete flag, so a transaction FPDS deletes stays in the copy. USAspending's monthly
Delta file (`FY(All)_All_Contracts_Delta_YYYYMMDD.zip`, about 1.2 GB, listed by `list_monthly_files`) marks
deletions with `correction_delete_ind = D`. With `--apply-deletes`, a run that sees a Delta file newer than
`deletes_from` in the manifest downloads it once, keeps only its `D` rows as a delete list
(`changes/deletes-YYYYMMDD.csv`: transaction key, file date) and passes it to `load.py apply --deletes`, which
removes those transactions from the new base and rebuilds their awards (an award with nothing left goes). A
transaction modified on or after the file's date is newer than the deletion and is kept. If the delete list
fails, the changes still apply and the run exits 7 (`ALERT`).

Tested on synthetic files only (tests/test_load.py, tests/test_sync.py); not yet run on a real Delta file. To turn
it on: run `sync.py --apply-deletes` once by hand on the Origin and check the log's "deletions listed / present"
counts, then add the flag to `usaspending-copy-sync.service`.

## Exit codes (sync.py)

0 done; 2 apply or a derived build failed, or a disk was short (old base stays live); 3 another run holds the
lock; 4 gap too long; 5 an export failed; 6 an export was empty or abnormally small; 7 applied, but the delete
list failed; 8 the assistance update failed (the assistance copy stays as it was).

## Assistance copy (grants, loans, direct payments, other; off unless `USASPENDING_ASSISTANCE_DB`)

With `USASPENDING_ASSISTANCE_DB` naming the assistance DuckDB file, the query service also answers assistance award
types (grants 02-05/F001/F002, direct payments 06/10/F006/F007, loans 07/08/F003/F004, other 09/11/-1/F005/F008-F010)
and questions over every type, from `assistance.py`. Without the variable nothing changes. When the file is missing,
unreadable, from another schema, or its `checked_through` (the last day a daily check came back clean, below) is
older than `USASPENDING_ASSISTANCE_MAX_AGE_DAYS` (default 3), assistance-only questions pass and every-type questions
are answered as before (contracts only, said in `messages`). Answers that read the copy carry `checked_through` as
their data date (the older of it and the contracts copy's).

Source files: `FY{YYYY}_All_Assistance_Full_{YYYYMMDD}.zip` (116 columns, one Parquet per year for
`build_assistance.py`; FY2008 on, as USAspending's searches start 2007-10-01) and the change file
`FY(All)_All_Assistance_Delta_{YYYYMMDD}.zip` (`list_monthly_files` with `"type": "assistance"`). The Delta file's
first column is `correction_delete_indicator` (`D` = delete; the older layout called it `correction_delete_ind`;
deletion rows carry only the upper-cased transaction key and a date). Daily changes come from a custom export
(`POST /api/v2/bulk_download/awards/`, `prime_award_types` every assistance code: `02`-`11`, `-1` and `F001`-`F010`,
the same codes as `assistance.py`'s `GROUPS`; `date_type` `last_modified_date`). Until 2026-12-20 the request left the
F codes out; most grant and loan transactions carry them, so the export came back empty and the copy missed every
change after 2026-12-04 while claiming to be current. Export file:
`All_Assistance_PrimeTransactions_<stamp>_1.csv` (more numbered files when large), the same 116 columns as the full
files. It has no delete flag (its `correction_delete_indicator_code` is data, not a deletion): an export only adds
and corrects.

    build_assistance.py PARQUET_DIR OUT.duckdb [--threads N --memory 20GB] [--last-full-fy YYYY]   full build
    build_assistance.py apply --db LIVE --out NEW --zip DELTA.zip...           new file = live + Delta files
    build_assistance.py apply --db LIVE --out NEW --export EXPORT.zip --since D --checked-through D
                                                                               new file = live + daily export
    build_assistance.py verify FILE                                            read-only check (JSON)

`--last-full-fy`: the last fiscal year USAspending had published a full file for when the files were fetched
(default: the newest year in the folder).

Tables: `atx` (every transaction, typed; `award_type_code` = its award's type), `aawards` (one row per award: its
latest transaction plus award values), `agap` (awards whose history starts before FY2008), `aaw_id` (displayed award
id, hash-sorted), `aaw_cfda` (every award's assistance listings), `aday` / `arday` (obligations per day, transaction type, award type, agencies, place country and
assistance listing; `arday` also per recipient), `arcp` / `arcpa` (distinct transaction / award recipients), `ameta`
(data date, `checked_through`, `copy_id`, coverage, files, Delta files and exports applied). No ART indexes: an update
never rebuilds one.

Freshness and completeness:

- `data_date`: what the full and Delta files hold, read from the data: the day of the newest `last_modified_date`
  in them, never later than the day before the (oldest) file's date and never moved back. The file names alone
  overstated it (2026-12: full files and a Delta file dated 12-15 whose rows ended on 12-04). `--data-date` on a
  full build overrides it. `ameta` also keeps `newest_last_modified` (the newest timestamp the copy holds; `/health`
  shows it, and `compare_live.py` checks it against live's last update).
- `checked_through`: every transaction modified up to this day is in the copy. It starts at the data date and moves
  only with a daily check whose window reaches back to it, so it never skips a day; it becomes exactly the day the
  export covers (never later than the cap for a reused file). A Delta file sets it to the new data date: a Delta file
  proves nothing about later days, so the old file's `checked_through` is never carried past it (the next daily
  check, in the same run, fetches from there). Only a one-day check with no rows may move it in
  `assistance.checked.json` beside the file (`{"copy_id", "checked_through"}`; it counts only while `copy_id` names
  the attached file); a longer window with no rows is a broken export.
- Complete (award-level answers): the copy holds the full file of every fiscal year from FY2008 through the last
  one USAspending published a full file for (at least the year before the data date's), and `checked_through`
  reaches back to the data date. A later fiscal year with no full file (FY2027 when the copy was built: no action is
  dated after 2026-09-30 yet) is fine: any action there gets a fresh `last_modified_date`, so a daily check brings it
  in. `coverage_end` = `checked_through`. A missed check beyond the staleness window makes answers pass to live.
- Never rolled back: a changed row older (`last_modified_date`) than the copy's row for its transaction is skipped,
  and so is a deletion of a row modified after it (after the Delta file's date when the deletion row has no date).
  So a monthly Delta file made before changes a daily export already brought in cannot undo them; its deletions of
  rows not touched since still apply.

Matching USAspending (usaspending-api master, 2026-12-17):

- An award's latest transaction is `action_date DESC NULLS FIRST, modification_number DESC NULLS FIRST,
  transaction key DESC`; the earliest is the same ascending with NULLs last (`load_transactions_in_delta.py`). Type,
  agencies, recipient, CFDA, end date and last-modified date come from the latest; date signed (first action date),
  start date and description from the earliest. Totals are sums of the transactions (`federal_action_obligation`,
  `face_value_of_loan`, `original_loan_subsidy_cost`).
- Award search values (`award_search.py`): Award Amount is the obligation sum (0 for loans); loans show Loan Value and
  Subsidy Cost instead; the displayed id is the FAIN, or the URI for type -1 or no FAIN; a type outside USAspending's
  list is "-1" with type description "NOT SPECIFIED". Fields outside the award group's field map
  (`elasticsearch_lookups.py`) come back null, as live returns them. Amounts are floats only when non-zero.
- History before FY2008: the full files' award totals (`total_obligated_amount`, `total_face_value_of_loan`,
  `total_loan_subsidy_cost`) minus the copy's sums is kept per award in `agap` and added to its totals; its
  description is the file's `prime_award_base_transaction_description`. Such an award's start date is unknown: a page
  showing or sorting by it passes. Its true first action is before FY2008, so the default window
  (`date_signed <= end`) still matches exactly. An update recomputes the gap of every award with a changed row from
  that row's award totals (the Delta file carries them too, and rows dated before FY2008), so a change to older
  history is followed; an award touched only by deletions keeps its gap.
- Spending over time sums `generated_pragmatic_obligation` (the subsidy cost for loan transactions, else the
  obligation) per fiscal period into the award category's bucket (the award's latest type: grant, direct payment,
  loans, insurance and other into Other; type -1 in no bucket). The award type filter reads each transaction's own
  type (`transaction_search`'s `award_category` vs `type`). Daily rollups make any window exact.
- spending_by_category: awarding / funding agency for assistance (same sum); PSC and NAICS add nothing for
  assistance (no codes). Recipient, country, state, CFDA and the other categories pass when assistance is asked
  for (live names them from reference tables the files do not carry). Sub-agency categories pass for assistance
  (see above: a sub-agency row's `code` is the sub-tier abbreviation, such as RUS, SBA or FEMA, with ids, its
  top-tier agency and slugs; the contracts copy answers them from `agencies.json`).
- spending_by_award_count buckets by award type; its window ignores `date_type` (live passes no time period object
  there, so the default rule applies).
- Filters: award types (one group per award search; a mix passes), agencies (exact names; awarding values OR'd,
  funding values OR'd), `program_numbers` (transactions: their own CFDA; awards: any transaction's CFDA, passing while
  an award with history before FY2008 could match), place of performance country (a state passes: the files carry
  no place-of-performance state code), award amounts (subsidy cost for loans), award ids (exact, case-sensitive;
  anything live's regexp cleaning would change passes), time period (no date type or `action_date`; others pass).
- Recipient text: live's unquoted search is a `phrase_prefix` query on the names' ngram "contains" fields (the
  upper-cased text anywhere in the name; award index: recipient name and raw parent name, transaction index: recipient
  and parent name) plus a prefix query on UEI/DUNS fields for a one-word term. A short prefix that reaches recipients
  only through an id passes (live expands it to at most 50 terms per shard); quoted terms and non-ASCII text pass.
- Ties at a page edge (live breaks them by its internal award id) pass. Pages past 10,000 results pass.
- Passes by design: keywords; Total Outlays (live's index sums File C rows treating missing parts as 0, the files
  only when every part is present; `USASPENDING_ASSISTANCE_OUTLAYS=file` answers from the files as the contracts copy
  does); `/api/v2/transactions/` for `ASST_` awards (live returns stored amounts that may be null, the files print 0);
  award detail; date types other than `action_date`.

Nightly: `sync.py --assistance DIR` (after the contracts run, or alone with `--assistance-only`). DIR holds
`assistance.duckdb`, `assistance.checked.json`, `assistance-state.json` and `changes/`. Two steps, each run even if
the other failed:

1. Delta files: every one listed after the copy's data date is downloaded and applied in date order (the source of
   deletions).
2. Daily check: one export of assistance transactions (every type, F codes included) modified from
   `checked_through` less 2 days to tomorrow, applied as changes (upsert by `assistance_transaction_unique_key`,
   touched awards rebuilt), then `checked_through` = today (a file USAspending made before this run and handed back
   caps it at the day before that file was made, even below the old value). No rows over a window longer than one
   day is a broken export, as for contracts: exit 8, nothing moves, the next run asks again. A check reaching back
   more than `--assistance-max-gap-days` (30) is refused. `--assistance-no-daily` skips it.

Repair (a copy whose `checked_through` claims more than it holds): one export from a given day through today, every
type, applied as changes; `checked_through` then becomes exactly the day it covers, even when earlier than the copy
claimed. The day must not be after the copy's current `checked_through` (apply refuses a gap) and must be within
`--assistance-max-gap-days` (raise it for this one run if needed). Pick the day of the copy's real newest change,
less a day (`build_assistance.py verify FILE` prints `newest_last_modified` once the file was made by this version;
before that, `SELECT max(last_modified_date) FROM atx` on a copy of the file):

    sync.py --assistance DIR --assistance-only --assistance-since YYYY-MM-DD --assistance-memory 9g

Next rebuild from full files: also load `FY2027_All_Assistance_Full_*.zip` (the 2026-12 build stopped at FY2026, so
FY2027 rows came only from the Delta file and daily exports), and pass `--last-full-fy` the newest year loaded.

Changes are applied with `build_assistance.py apply` in the copy's image (no network, 5 GB cap, DuckDB 3 GB),
checked (`verify`), and renamed over `assistance.duckdb`; the previous file stays as `assistance.prev.duckdb` (a hard
link) for a rollback by hand. The query service sees the new file (and a new `assistance.checked.json`) within 5 s
and keeps running queries on the old one. Any failure leaves the live file and `checked_through` unchanged and exits
8 (`ALERT`); once `checked_through` is older than the staleness window, assistance answers pass to live. Rows dated
before FY2008 are left out, as in the full files.

To turn it on (after a live compare): build the file from full files on a big machine, copy it to the Origin, mount
its folder read-only into the query service and set `USASPENDING_ASSISTANCE_DB`, add `--assistance DIR` to the sync
unit, then add the assistance questions' tools to the copy's tool list.

## File C copy (account rows by award; off unless `USASPENDING_FILEC_DB`)

With `USASPENDING_FILEC_DB` naming `build_filec.py`'s DuckDB file, the query service answers
`POST /api/v2/awards/funding/` (get_award_funding) from it, and award detail can take its account sums from it.
Without the variable nothing changes. No tool is switched on by this: add `get_award_funding` to the copy's tool list
only after a clean live compare.

Source: USAspending's custom account download, one per fiscal year, FY2017 (the first DATA Act submissions) to the
current one: `POST /api/v2/download/accounts/` with `{"account_level": "treasury_account", "filters":
{"submission_types": ["award_financial"], "fy": N, "period": 12, "agency": "all"}}`. The zip holds
`*_Contracts_AccountBreakdownByAward_*_N.csv`, `*_Assistance_..._N.csv` and `*_Unlinked_..._N.csv`.

USAspending's generator fails on the whole-year file for FY2020 on, so those years come as one download per toptier
agency (`"agency"`: USAspending's internal toptier id), saved by the agency downloader as
`zips-agency/FY{N}/CODE_FY{N}Q1-P12_CODE_TAS_AccountBreakdownByAward_<generated>.zip` (CODE = toptier code). Same
generator, same columns (the agency filter only narrows the rows: each Treasury account belongs to one agency);
`stage` checks every CSV's header against the same required list either way, and a test stages one CSV set both
ways and gets identical rows. `stage` takes one fiscal year's zips as files, folders or globs and treats them
together as that year:

- whole-year and one-agency zips of the same year are refused together (they hold the same rows);
- of two zips for the same agency (fetched again), the newest by the generated time in its name is kept (the
  others are listed in the year's JSON as `skipped`); a zip named twice counts once;
- a row identical in every kept column in two agencies' zips stops the stage (overlapping downloads or a renamed
  zip would otherwise count it twice);
- the year's JSON lists each zip with its agency code, rows and reporting agency names.

`verify` reports `agencies_by_fy` (`"all"` for a whole-year file, else the codes staged) and, with `--agencies
agency_ids.txt`, fails when a listed agency is missing from a year split by agency (`missing_agencies`); `--done-log
agency_done.log` excuses an agency recorded as `empty FY{N} CODE` (no rows that year), and `--allow-missing` turns
the failure into a warning. `build --agencies ... --done-log ...` runs that check before renaming the file in.

What a download holds
(usaspending-api `download/delta_downloads/award_financial.py`, `delta_models/award_financial_download.py`):

- Every submission of fiscal year N: monthly periods 1-12 and quarters 1-4 (period 12 is only the upper bound). One
  row per `financial_accounts_by_awards` row: `transaction_obligated_amount` is that period's obligation,
  `gross_outlay_amount_FYB_to_period_end` the row's own cumulative outlay (not only the year-end's).
- Rows whose obligation, outlay and USSGL 4872/4972 adjustments are all zero or empty are left out of the download.
  `/awards/funding/` still lists them: an award with no rows in the file passes (`USASPENDING_FILEC_EMPTY=answer`
  answers "no rows" instead, once compares show such awards are rare), and an award with some rows could still miss
  an all-zero row (the compare would show it as a row count difference).
- `award_unique_key` is the generated id of the award the row is linked to (the same key the contracts and
  assistance copies use), empty when unlinked. `last_modified_date` is the submission's publication date.
  `submission_period` is `FY2019Q2` (quarterly: period = quarter x 3) or `FY2021P07` (monthly: quarter = its quarter).
- The FY2019 sample (DoD, quarterly that year) holds Q1-Q4 rows; its "assistance" sample's rows have no award key,
  agency or award type: they are unlinked rows (the `Unlinked` file's layout), with PIIDs or FAINs.

Mapping to `/awards/funding/` (`awards/v2/views/funding.py`): `transaction_obligated_amount`,
`gross_outlay_amount` (the row's `gross_outlay_amount_by_award_cpe`), `disaster_emergency_fund_code`,
`federal_account` = `federal_account_symbol`, `account_title` = `federal_account_name`, `object_class` /
`object_class_name` = `object_class_code` / `_name`, `program_activity_code` / `_name`, `reporting_fiscal_year`,
`reporting_fiscal_quarter`, `reporting_fiscal_month` (the period), `is_quarterly_submission`. The agency names are the
award's toptier awarding and funding agencies (from the award, not the row), with slugs; their four numeric ids are
USAspending's internal ids, null in the copy (compare skips them unless `--strict-ids`). Live shows only submissions
whose window is revealed, sorts by one field (Postgres: NULLs last ascending, first descending) with no tie-breaker:
any tie on or beside the page passes, and text sorts pass where collation could change the order.

Award detail (`awards/v2/data_layer/orm.py`): per disaster code (rows whose code is in USAspending's code table),
obligations summed over every submission and outlays (gross outlay + 4872 + 4972) over each agency's final submission
of each fiscal year (its submission in the year's latest revealed window, `populate_is_final_balances_for_fy.py`),
ordered by obligation (ties pass); `total_outlay` sums the final submissions' rows that have a gross outlay, null when
the final submissions sum to zero. With the subaward copy also on, award detail answers contracts and IDVs
(`award_detail.py`, above); the File C snapshot's publish dates also decide each agency's `has_agency_page`.

    build_filec.py stage ZIP|DIR|GLOB... STAGE_DIR   one year -> STAGE_DIR/filec-FY{N}.parquet + .json (counts)
    build_filec.py build STAGE_DIR filec.duckdb      every staged year -> one file (fc, fc_ids, fc_sub, fc_meta)
    build_filec.py verify filec.duckdb [--agencies agency_ids.txt --done-log agency_done.log]
                                                     read-only check (JSON; exit 1 on a problem)
    build_filec.py stale filec.duckdb ref/filec_submissions.json   which fiscal years to download again

Each CSV is read single-threaded and strictly (a malformed row stops the stage) and counted twice, by DuckDB and by
Python's csv module; the counts must agree, and amounts, dates and periods that do not parse stop it. `build` checks
the staged counts again and runs `verify` (counts against `fc_meta`, the CSV counts, sort order, one publication date
per submission, contiguous years) before renaming the file into place.

Freshness (checked per answer; any failure passes):

- `ref/filec_submissions.json` (`ref_snapshot.py --only filec`, about 20 requests): the revealed submission windows
  (`/api/v2/references/submission_periods/`) and every agency's revealed submissions with their publication dates
  (`/api/v2/reporting/agencies/publish_dates/`, FY2017 on). It must be under `USASPENDING_FILEC_SNAPSHOT_MAX_HOURS`
  (24) old: refresh it daily, after the contracts sync.
- The file must hold every fiscal year from FY2017 to the newest revealed window's (so the new fiscal year's file is
  needed once its first window is revealed).
- No agency that reported rows for the award, nor its awarding or funding agency, may be stale: a revealed submission
  missing from the file, published again since (its date differs from the file's), or in the file but no longer on
  live. Agencies are matched by name (the file has the CGAC name, the snapshot the toptier name); an unmatched name
  counts as stale. File C is published monthly, and agencies republish earlier periods, so this is what keeps answers
  exact between downloads.
- No row elsewhere in the file shares the award's PIID (with its parent PIID), FAIN or URI while unlinked or linked
  to another award (USAspending may link it to this award later); the award must be in the contracts copy (or the
  assistance copy, for `ASST_` ids) with the agencies its rows name.

Building on the Origin (in the copy's image, no network, as the other builders), from the File C folder DIR (the
downloads: `zips/` with the FY2017-FY2019 whole-year zips, `zips-agency/FY2020`... with one zip per agency,
`agency_ids.txt`, `agency_done.log`):

    cd DIR
    for fy in 2017 2018 2019; do python3 build_filec.py stage zips/FY${fy}*.zip stage --fy $fy; done
    for fy in $(seq 2020 2026); do
      python3 build_filec.py stage zips-agency/FY$fy stage --fy $fy --agencies agency_ids.txt --done-log agency_done.log
    done
    python3 build_filec.py build stage filec.duckdb --threads 4 --memory 8GB --agencies agency_ids.txt --done-log agency_done.log
    python3 build_filec.py verify filec.duckdb --agencies agency_ids.txt --done-log agency_done.log
    python3 ref_snapshot.py --out ref --only filec     (network; the daily snapshot)
    python3 build_filec.py stale filec.duckdb ref/filec_submissions.json

(Years already staged stay: staging FY2020 on does not touch FY2017-FY2019's files. Stage FY2027 the same way once
its zips exist; `build` needs every year from FY2017 contiguous.)

Monthly refresh (`filec_refresh.py`, unit `usaspending-copy-filec.service` and its timer, the 20th at 14:00 UTC;
off by default). Each run asks for the current and the previous fiscal year once per agency in `agency_ids.txt`
(about 220 downloads), downloads each zip into `zips-agency/FY{N}/` beside the older one and checks it, then stages
each year that got a new zip, builds with the agency check, and only then moves the superseded zips to `zips-superseded/FY<year>/` (kept, never deleted, and outside the build's folder). The new file
replaces the live one by rename (the service opens it within 5 s); a stage or build failure keeps the live file
(exit 6). Pacing: one request at a time, at least 3 s apart (`--gap`, never under 2) including status polls and
downloads; a 403, a 429 or "Access Denied" stops the run at once (exit 2); before every request it waits while the
contracts sync, the compare or a reference refresh is active, or the pause file exists (exit 4 after 12 h). An
agency whose generation fails keeps its older zip (exit 5 after the build). `refresh_done.log` records each agency
fetched in the month's run, so a run that stopped resumes where it left off. The unit's name matches the copy units'
failure mail. Older years are not refetched by this; `build_filec.py stale` still names a year an agency republished
(fetch it with the agency downloader for that year, then stage and build as above).

To enable it on the Origin (after the full build above):

    sudo ln -s DIR /var/lib/usaspending-filec        (the unit's --dir; the live file is DIR/filec.duckdb)
    python3 filec_refresh.py --dir DIR --out DIR/filec.duckdb --dry-run      (lists the downloads; no requests)
    touch /var/lib/usaspending-filec/refresh-enabled    (the unit's ConditionPathExists; rm it to turn it off)
    sudo systemctl start usaspending-copy-filec.service  (a first run now, or wait for the timer)

`install-units.sh` installs and starts the timer like the others, but each run is skipped until `refresh-enabled`
exists. Do not run the agency downloader for the same years while the refresh runs (they would ask twice).

To turn it on: mount the file's folder read-only into the query service, set `USASPENDING_FILEC_DB`, refresh the
snapshot daily, run `compare_live.py --only get_award_funding`, then add the tool.

## Subawards (search_subawards, get_award_subaward_count, award detail's subaward totals)

`get_subawards.sh DIR` downloads USAspending's subaward bulk files; `build_subawards.py` loads them into one DuckDB
file; `subawards.py` answers from it when `USASPENDING_SUBAWARDS_DB` names it (off otherwise; every call passes).

Downloads. USAspending's subaward bulk generation fails for a whole fiscal year (FY2011, about 43k rows: a generic
"An error occurred"). `get_subawards.sh DIR` asks for them in quarter windows instead (`WINDOW=month` for month
windows; `YEARS="2011 2012"` for some years; default FY2011 through the current one), with the same rules as the
File C downloaders: one request at a time, at least `GAP` (3, never under 2) seconds apart including polls and
downloads, a stop on a 403, 429 or "Access Denied" (exit 2), waiting while another USAspending job runs. Only windows
that ended before today are asked. A quarter that fails is asked again as its three months; a month that fails is
logged and asked again on the next run (exit 1). Each zip is checked (`zipfile.testzip`, holds a CSV) before
`DIR/done.log` records it; windows listed there (done or empty) are skipped, so the script can simply be run again.
Zips land in `DIR/zips/` as `FY2011Q1_<file name>.zip`. `TAIL=1` also asks the window not yet ended, from the start of
the current quarter (month) through 366 days later, the most one request may span, labelled
`TAIL{start}_{end}_{today}` (asked again each day it runs; the loader uses the newest).

    nohup ./get_subawards.sh DIR >/dev/null 2>&1 &        then: tail DIR/run.log DIR/done.log

What live answers (usaspending-api `awards/v2/views/subawards.py`, `count/subaward_count.py`,
`etl/.../update_postgres_award_with_subaward_counts.py`, `search/delta_models/subaward_search.py`):

- `/api/v2/subawards/`: rows of `subaward_search` whose `unique_award_key` is the requested id, ordered by the sort
  column (desc NULLS LAST, asc NULLS FIRST) then `broker_subaward_id`; `id` is `broker_subaward_id`.
- `subaward_count` / `total_subaward_amount` (the count endpoint and award detail): `count(*)` and
  `sum(coalesce(subaward_amount, 0))` of the award's rows; 0 and null without rows.
- `subaward_search` keeps broker subawards with a subaward number, action date and amount, joined to awards on the
  generated id; the broker gives every subaward of a contract award the award's earliest FPDS action date.

What the files hold: the bulk download reads ids from the subaward search index, which holds only rows whose PRIME
award's base action date is on or after 2007-10-01 (`subaward_es_view.sql`), filtered on the subaward's action date
(`sub_action_date`) between the window's dates. `*_Contracts_Subawards_*.csv` (d1) carries `subawardee_name` from
the same column as `recipient_name`; `*_Assistance_Subawards_*.csv` (d2) carries the raw name, so assistance awards
pass. No file carries `broker_subaward_id`: `id` is null (as every internal id in the copy; compare skips it) and
live's order among equal sort values is unknown.

Answered only for contract and IDV ids the contracts copy holds, otherwise passed:

- the tail window is at most `USASPENDING_SUBAWARDS_MAX_AGE_DAYS` (3) days old by its generation day
  (`subawards_stale`; every answer reads the tail), and every window holding a day from the award's first day
  through the tail's end is no older than its tier allows (`subaward_window_stale`): 3 days for windows that ended
  within 183 days, `USASPENDING_SUBAWARDS_WARM_MAX_AGE_DAYS` (10) within two years,
  `USASPENDING_SUBAWARDS_COLD_MAX_AGE_DAYS` (35) before; a window of unknown age (an empty window from an older
  `done.log` line) fails closed. The answer's `data_date` is the oldest generation day among those windows. Why
  every window of the award's life: a row sits in the window of its own `sub_action_date` (the bulk download's
  `action_date` filter maps to `sub_action_date`, `SubawardSearchTimePeriod`), which can be any day of the prime
  award's life, and a late or corrected report can land in any of them. Nothing in a row says which windows changed:
  `action_date` is the prime award's earliest action and `last_modified_date` is the prime award's
  (`subaward_search.py`), so the bulk download's `last_modified_date` filter cannot find changed subawards;
- the prime award's base action date is on or after 2007-10-01: its rows carry it (one value, else
  `subaward_base_dates`), or with no rows the copy's earliest action of the award is its base (modification 0) and on
  or after that day (`subaward_award_before_index`);
- the downloaded windows cover every day from the award's first action date through the newest tail's end
  (`subaward_window_missing`, `subawards_no_tail`). Not checked further: a subaward dated before its prime award
  began or after the tail's end;
- search_subawards also passes with no `award_id` (`subawards_all_awards`: the files miss pre-FY2008 primes), an
  internal numeric id, `sort: id`, ties on the sort value touching the page unless the tied rows read the same
  (`sort_ties`), text orders where Postgres collations could differ (`subawards_collation`), over 20,000 rows.

Building, in the copy's image (no network), after `get_subawards.sh` (with `TAIL=1`) has finished:

    python3 build_subawards.py build DIR DIR/stage DIR/subawards.duckdb    stages each window (kept: a rerun stages
                                                                         only new zips), builds, verifies, renames
    python3 build_subawards.py verify DIR/subawards.duckdb --dir DIR --recount
                                                                         rows and amounts per window against the
                                                                         zips read again, done.log, award sums

Each CSV is read strictly and counted twice (DuckDB and the csv module); those counts, done.log's row count for the
window, parsing every amount and action date, and every row falling inside its window must all hold or the stage
stops. Every column is kept as text, with typed `sa_key`, `sa_amount`, `sa_action_date`, `sa_base_date` beside them.
Tables: `sub_contract`, `sub_assistance`, `sub_award` (rows and amount per prime award key), `sub_window`,
`sub_meta`. An empty window has no zip and so no date: the build stops unless `--allow-empty`.

To turn it on: mount the file's folder read-only into the query service and set `USASPENDING_SUBAWARDS_DB`, run
`compare_live.py --only search_subawards,get_award_subaward_count`, then add the two tools to `USASPENDING_COPY_TOOLS`.

### Tiered refresh (usaspending-copy-subawards.timer, off by default)

Asking all ~65 windows again every 3 days would be about 150 bulk generations a week. Most changes land in recent
windows (subawards are reported by the end of the month after the subaward, many later, and corrected or deleted at
any time), so each window is asked again by how long ago it ended (`build_subawards.TIERS`):

| tier | windows | asked again every | answers use it while at most |
|---|---|---|---|
| hot | the tail, and windows that ended within 183 days (2 to 3 quarters) | 2 days | 3 days old |
| warm | ended within two years (about 6 quarters) | 7 days | 10 days |
| cold | older (about 56 quarters from FY2011) | 28 days | 35 days |

`get_subawards.sh` with `REFRESH=1` runs the ordinary pass (windows that ended and were never asked, such as the
quarter just ended), then asks the windows `build_subawards.py plan DIR` says are due: every due hot window and the
tail, and warm and cold windows most overdue first, at most `MAX_PER_RUN` (12) a run, topped up with windows past
half their interval up to a day's average share, so windows downloaded together spread out over the first cycle
(a simulated year of daily runs from 64 quarters downloaded on one day: no run past the cap, no window past its
limit). A window asked again gets a new `done.log` line and zip; the build reads only a label's newest line, so a
window's rows are replaced whole and never mixed with an older download of it. A refreshed quarter that fails keeps
its older zip (it is not split into months, which would overlap it) and ages until the next run asks it. With
`BUILD=1` it then builds when `done.log` is newer than `subawards.duckdb` (in the copy's image, no network; the live
file changes only by the build's rename after verify), and `build_subawards.py prune` moves replaced zips to
`zips-superseded/`, keeping one previous zip per window and deleting older ones (older tails count as one window).
Empty windows are now recorded with the time asked (`empty LABEL 2026-12-20T16:31:05Z`), which is their date.

Request volume, with ~65 quarters: about 10 hot fetches (the tail and two quarters every 2 days), 6 warm and 14 cold
a week, so about 30 bulk generations a week against ~150 for everything every 3 days. Each is one POST, the status
polls (5 s apart for the first half minute, then 30 s; about 10-25 for a quarter that takes 5-10 minutes to
generate) and one download: roughly 400-800 requests a week, one at a time, at least `GAP` (3) seconds apart. The
same rules as every USAspending job here: a 403, 429 or "Access Denied" stops the run (exit 2); it waits while the
contracts sync, compare, File C refresh or a reference refresh is active or `/run/usaspending-pause` exists (exit 4
after `MAX_WAIT_MIN`, 720 in the unit). Exit 1: built, but some windows failed (their older zips used); exit 6: the
build failed and the live file stayed; exit 3: another run holds the folder.

Run steps (on the Origin):

1. Download every window once into the folder the unit uses (or link it there), owned by the account that runs the
   origin server: `TAIL=1 ./get_subawards.sh /var/lib/usaspending-subawards` (and `YEARS="2008 2009 2010"` for
   awards begun in FY2008-FY2010). Build and verify once by hand as above.
2. Mount `/var/lib/usaspending-subawards` read-only into the query service and set `USASPENDING_SUBAWARDS_DB` to its
   `subawards.duckdb`.
3. Dry look at what a run would ask: `python3 -I build_subawards.py plan /var/lib/usaspending-subawards` (asks
   nothing).
4. Turn the refresh on: `touch /var/lib/usaspending-subawards/refresh-enabled` (the timer runs daily at 16:30 UTC;
   `rm` the file to turn it off again). Watch `journalctl -u usaspending-copy-subawards` and the folder's `run.log`;
   `/health`'s `subawards.windows_over_max_age` lists windows that answers currently pass on.

## USAspending's database download (off unless `USASPENDING_DUMP_DB`)

USAspending publishes its whole database monthly as one zip (`usaspending-db_YYYYMMDD.zip`, about 190 GB): a
PostgreSQL `pg_dump --format=directory` folder, `toc.dat` plus one gzip file of COPY text per table. It holds the
tables live answers from, so the eight hosted tools the contracts copy could not answer exactly can be answered from
it: search_recipients, autocomplete_recipient, get_recipient_profile, get_recipient_children, search_subawards,
get_award_subaward_count, get_award_funding and get_award_detail's File C and subaward fields.

No PostgreSQL restore: `dump_tables.py` reads `toc.dat` (archive versions 1.12 to 1.16), `dump_restore.py` streams
each wanted table's file out of the zip (never unzipped), decompresses it in Python and has DuckDB read the COPY text
from a pipe into Parquet, the columns the tools need only. The COPY escapes, NULLs, numerics, timestamps and arrays
are converted exactly (arrays stay Postgres array text); each part's row count is checked against its lines and its
end-of-data marker, so a cut-off or damaged file fails instead of loading short. `build_dump.py build` then makes one
read-only DuckDB file, `verify` checks it against the Parquet, and `delta` makes the nightly file of what changed
since the dump. `dumpdb.py` answers from them; `compare_dump.py` checks it against live.

| Tool | Live endpoint | Dump tables used |
|---|---|---|
| search_recipients | POST /recipient/ | recipient_profile (amounts recomputed from transaction_search + the nightly delta) |
| autocomplete_recipient | POST /autocomplete/recipient/ | recipient_profile (the rows the recipient index is built from) |
| get_recipient_profile | GET /recipient/{hash-level}/ | recipient_lookup, recipient_profile, duns, transaction_search, ref_country_code |
| get_recipient_children | GET /recipient/children/{uei or duns}/ | transaction_search, recipient_lookup, recipient_profile |
| search_subawards | POST /subawards/ | subaward_search, award_search |
| get_award_subaward_count | GET /awards/count/subaward/{id}/ | award_search.subaward_count (checked against subaward_search) |
| get_award_funding | POST /awards/funding/ | financial_accounts_by_awards + treasury_appropriation_account, federal_account, object_class, ref_program_activity, submission_attributes, dabs_submission_window_schedule, agency, toptier_agency |
| get_award_detail (File C, subawards) | GET /awards/{id}/ | the same File C tables + disaster_emergency_fund_code; award_search |

What keeps answers exact after the dump's date (anything unproven passes with a reason):

- the dump is at most 45 days old (`USASPENDING_DUMP_MAX_AGE_DAYS`);
- recipients need the nightly delta for this dump, made today or yesterday from a contracts copy (and, for every
  answer that includes assistance amounts, an assistance copy) current within 3 days. The delta replaces changed
  transactions and adds new ones; profile amounts are recomputed the way the nightly restock does for both possible
  restock days, and an answer passes when they differ. A recipient new since the dump, a name the newer data spells
  differently, ties at a page edge, a newest transaction that is an assistance row (its business categories are not
  computed here) all pass;
- autocomplete answers only when every Elasticsearch shard would return every matching name (no more distinct
  matches than its shard size) and both readings of the word splitter agree;
- subawards: the files-based subaward copy holds the same rows for the award (its date then stands), or the dump is
  at most 3 days old (`USASPENDING_DUMP_SUBAWARDS_MAX_AGE_DAYS`);
- File C: USAspending's submission snapshot (`ref/filec_submissions.json`, under 24 hours old) shows no submission
  the dump lacks or that was published again since, no File C row USAspending could still link to the award, and the
  award's agencies agree with the contracts copy.

Each of the eight paths asks the download first and falls back to the handler it had (the File C and subaward copies,
or a pass); when both pass the download's reason is reported. Recipient answers carry the delta's contracts date,
subaward answers the subaward copy's date (or the dump's), File C answers the copy's date. Nothing changes until
`USASPENDING_DUMP_DB` is set; the tools move to the copy only when they are added to `USASPENDING_COPY_TOOLS` after
`compare_dump.py` matches.

### Size and time (estimates until the inventory measures the real zip)

`dump_restore.py plan` prints per-table estimates from the zip's real member sizes (assumed: gzip text 6x, Parquet
0.12x of the text, 120 MB/s parse). Before it: transaction_search is most of the work (perhaps 50 to 80 GB of the
zip, read once as a stream; 26 of its columns kept); the other tables together are a few GB. Expect Parquet of 40 to
80 GB, a query file of about the same, and DuckDB temp files; peak extra disk about 150 to 200 GB beside the zip.
Convert about 3 to 6 hours, build 1 to 2 hours, verify minutes; the nightly delta minutes. DuckDB runs with 2 threads
and 2 to 3 GB of memory, under `nice`, one table at a time. Nothing is deleted: the new files go to a new folder
beside the current copy.

### Running it (in the copy's image, no network)

    IMG=<the copy image>; Z=<folder holding the zip>; W=<new work folder on the data disk>
    run() { docker run --rm --network none --memory 6g --cpus 2 --init -v "$Z":/zip:ro -v "$W":/w "$IMG" nice python3 -I "$@"; }
    run dump_restore.py inventory /zip/usaspending-db_YYYYMMDD.zip /w/work      # reads toc.dat only; inventory.json
    run dump_restore.py plan /w/work /w/parquet                                  # sizes, order, disk check
    run dump_restore.py convert /zip/usaspending-db_YYYYMMDD.zip /w/work /w/parquet   # resumable; exit 1 on any failed part
    run build_dump.py build /w/parquet /w/dump.duckdb --temp /w/tmp               # verifies before renaming into place
    run build_dump.py verify /w/dump.duckdb --parquet /w/parquet

Nightly, after the contracts (and assistance) sync, with the copy files mounted read-only:

    run build_dump.py delta /w/dump.duckdb /w/delta.duckdb --copy <copy.duckdb> --assistance <assistance.duckdb> \
        --changes-through <the copy's data date> --checked-through <the assistance copy's checked-through date>

Then a side-by-side query service with `USASPENDING_DUMP_DB=/w/dump.duckdb` and
`USASPENDING_DUMP_DELTA_DB=/w/delta.duckdb` mounted read-only, and
`python3 compare_dump.py --copy-url <its URL>` (at most 100 live requests, 2 s apart, stops on a 403). Tools that
match go into `USASPENDING_COPY_TOOLS` in one batch.

`tests/make_dump_fixture.py` remakes the small synthetic download the tests read (`tests/fixtures/`) with any
PostgreSQL 14 to 17; `USASPENDING_TEST_PG_BIN` also checks it against `pg_restore --list`.

## compare_live.py

    python3 compare_live.py --copy-container mcp-origin-usaspending-copy-1            on the Origin
    python3 compare_live.py --copy-container mcp-origin-usaspending-copy-1 --ssh HOST from another machine
    python3 compare_live.py --copy-url http://127.0.0.1:8080 --only search_awards,get_award_detail

Recipient questions whose path holds `{id}` or `{uei}` take them from live's own recipient search first (one live
call per keyword), so profiles and children of a child (Booz Allen), parents (Lockheed Martin, Leidos, General
Dynamics), a university and a small business are compared without known hashes. A `?year=` in a question's path is
sent to the copy as a parameter.

About 175 questions (plus the day totals) across every tool the copy answers or may answer (`get_award_funding` passes until the File C copy is on, `search_subawards` and `get_award_subaward_count` until the subaward copy is on; the `assistance:` ones until the assistance copy
is on; a contracts-only answer's assistance figures are not compared), each sent to the copy and to api.usaspending.gov (2 s apart);
counts, totals, top results and award amounts are compared (category rows: every field). Grant, loan and direct-payment questions ask for every
code of the group, F codes included (`assistance.py`'s `GROUPS`). One copy-only question checks the assistance
copy's freshness: its `newest_last_modified` (from the copy's `/health`) may trail live's awards `last_updated`
(already asked; no extra live call) by at most 3 days. Exit 1 on any mismatch. A copy pass is listed, not
counted. `internal_id` is null in copy answers (no bulk file has USAspending's internal ids); counted only with
`--strict-ids`. Where live's award search amount differs from live's own award detail and the copy equals the award
detail, it prints a note instead of a mismatch.
