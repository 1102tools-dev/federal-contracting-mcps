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

## Nightly refresh and derived files

`sync.py` (unit `usaspending-copy-sync`, daily) makes a new base folder every run (live base + changed records,
`load.py apply`). Each run fetches two exports:

- every contract transaction with `last_modified_date` from the day the last good run covered
  (`changes_through` in `manifest.json`) minus 2 days, so a failed run or days offline leave no gap. A gap
  over `--max-gap-days` (30) is refused: `ALERT`, exit 4, nothing changes, the copy goes stale and passes
  through. Fetch it anyway with `sync.py --since YYYY-MM-DD`, or rebuild from full files.
- Department of Defense transactions by `action_date`, 84-96 days before each day the first export covers.
  DoD actions reach USAspending about 90 days after signing with their original `last_modified_date`
  (measured on the 2026-12-18 base: DoD rows stop at action week 2026-09-14; their `last_modified_date` is a
  median 20 days after the action), so the first export alone never sees them.

`data_date` and `changes_through` advance only when both exports are applied and the new base is live. A run
first removes what a failed run left (`base-*.tmp`, `scratch/`, partial downloads, builder temp folders, and
unpromoted bases except the newest). Builders and apply run with `--init`, a memory cap with no swap (apply and
hot build 5 GB with DuckDB at 3 GB, slim 2 GB) and a label the unit's `ExecStopPost` uses to kill leftovers. The query service also reads two derived files per base from the fast internal disk
(`/var/lib/usaspending-copy-hot/<base>/`, mounted as `/hot`), and uses each only when its metadata names the
live base:

- `fts-slim.sqlite` (`build_slim_fts.py`): contentless copy of the keyword index; about 40 min.
- `hot.duckdb` (`build_hot.py`): side tables for transactions, IDV children, recipients, autocompletes,
  award display and the keyword transaction search (`tx_kw`, `tx_names`: about 7.5 GB and 10 min of the
  build); about 40 min at 5 GB / 2 CPUs (its `hot_tx_award` index does not fit and is skipped).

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
