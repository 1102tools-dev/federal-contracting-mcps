# USAspending contracts copy (origin server)

Hosted USAspending keeps all 55 tools. Seventeen of them answer from this contracts-only copy instead of
passing every call to api.usaspending.gov; anything the copy cannot answer exactly (a grant, an
unsupported filter, a stale copy) still passes through. The local install is unchanged.

Status: being built. Nothing here is live yet.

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

- Keyword search (`filters.keywords`): each keyword matches when it is a prefix of the PIID, or a
  phrase whose last word may be partial (Elasticsearch `phrase_prefix`) in any of: recipient name,
  NAICS description, PSC description, PSC code, award and transaction descriptions, recipient and
  parent UEI/DUNS. Several keywords are OR'd. SQLite FTS5 (`detail=full`) supports the same phrase
  query with a prefix on the last word.
- Transaction-level keywords (spending_by_transaction, spending_by_category) match each transaction on
  its own fields, not its award's: the award's name and code fields match every transaction of it, the
  transaction description (stemmed singular, Lucene `minimal_english`) only the transactions that say
  so; the award description is not a field. spending_by_transaction (`keyword_search` upstream) also
  reads agency, parent recipient, place and award type names and exact code terms: name matches add
  every transaction of those awards, award type names and code-like terms are passed on.
- Recipient id: `MD5(UPPER('uei-' || uei))`, or `'duns-' || duns` without a UEI, formatted as a UUID,
  plus `-P` / `-C` / `-R` for the recipient level.
- `awarding_agency_id` / `agency_slug` in search results are the top-tier agency's id and slug from
  `/api/v2/references/toptier_agencies/` (VA 561, GSA 614, DoD 1173). Sub-agency ids come from the
  agency autocomplete.
- No bulk source has USAspending's internal numeric ids (`internal_id`, award `id`, IDV children's
  `award_id`, `last_record_unique_id`). Copy answers return them as null; a numeric id as input passes
  through.
- Subaward totals: `POST /api/v2/bulk_download/awards/` with `sub_award_types: ["procurement"]`.
  File C award totals: `POST /api/v2/download/accounts/` with `submission_types: ["award_financial"]`
  ("Account Breakdown by Award"). Both are generated on request and take a long time.

## Layout

    copy-data/                     (mounted read-only into the query service)
      base-YYYYMMDD/copy.duckdb    tx (all transactions), awards (latest transaction + totals)
      base-YYYYMMDD/fts.sqlite     keyword index, one row per award
      overlay-YYYYMMDD.*           changes since the base, plus tombstones for replaced/deleted rows
      manifest.json                names the live base and overlay; replaced in one step
      DISABLED                     kill switch: every call passes through

`load.py base` builds a new base folder from the full files; it never changes a live one.

FY2023 test build (one year, 3 threads, 4 GB): 6,693,910 transactions and 5,923,153 awards, totaling
$760,331,314,067.09, which matches USAspending's published FY2023 figures. Sizes: 7.32 GB DuckDB (all
columns, transactions + awards + indexes) and 2.62 GB keyword index, so roughly 200 GB for FY2007 onward.
Time: 288 s. A PIID lookup takes 3 ms; keyword matches take under 1 ms.
