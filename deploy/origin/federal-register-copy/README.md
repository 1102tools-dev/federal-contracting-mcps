# Federal Register copy (origin server)

The hosted Federal Register server answers from the origin server's own copy of the Federal Register:
every document record since 1994 plus full text. It calls federalregister.gov only when the copy cannot
answer a question, and falls back to an older copy answer when federalregister.gov is down or limiting.
When the origin server itself is down, the Cloudflare Worker's backup container passes every call
straight to federalregister.gov, as before. Local installs and the PyPI package never use the copy.

## Sources (checked 2026-12-18)

- **Document records:** the API's own `documents.json`, asking for every field `get_document` returns,
  1,000 per call, one week per call. Each record is exactly the object `/documents/{number}.json` returns
  (checked field by field). 1,015,236 documents from 1994-01-01; about 4.3 GB of JSON; about 1,700 calls.
  The API refuses to page past 10,000 results, so windows over 1,000 split in half.
- **Full text, 2000 on:** govinfo's bulk XML (`https://www.govinfo.gov/bulkdata/json/FR` lists years,
  months and files; one `FR-YYYY-MM.zip` per month, about 10 MB, plus daily `FR-YYYY-MM-DD.xml`). Each
  document ends with `<FRDOC>[FR Doc. <number> Filed ...]</FRDOC>`. The bulk XML has none of the API's
  fields (agency slugs, topics, page views), so records come only from the API.
- **Full text, 1994-1999:** no bulk file. `load.py backfill` fetches each document's `raw_text_url`,
  one every 2 s (about 200,000 documents, a few days). Until a year reaches 98% coverage, keyword
  searches that reach into it go to the live API.
- **Public inspection and the agency list:** one call each, saved as files.

## What the copy answers

| Tool | From the copy | Notes |
|---|---|---|
| `get_document`, `get_documents_batch` | yes | Exact records. Page views and regulations.gov comment counts can be up to a day old. A number the copy does not have goes live. |
| `search_documents` without a keyword | yes | Same filters, count, order, paging links and description as the API. |
| `search_documents` with a keyword | yes | SQLite FTS5 over title, abstract and body (agency header lines left out, as the API does). Counts are within a few percent of the API's search; relevance order is close, not identical. |
| `get_facet_counts` | yes | All facets, same buckets and names. |
| `open_comment_periods`, `far_case_history` | yes | Built from the searches above. |
| `get_public_inspection` | yes | Saved every 5 minutes; older than 15 minutes goes live. |
| `list_agencies` | yes | Saved daily. |

The copy passes (the live API answers) on anything it does not understand, an unknown agency slug (so
the API's own error comes back), paging past the API's limit, a copy older than 3 hours for dates after
its newest issue, or the `DISABLED` file.

## Layout

    /var/lib/federal-register-copy/          (mounted read-only into the query service)
      manifest.json                          names the live copy folder
      copy-YYYYMMDDHHMM/copy.sqlite          docs (exact JSON, zlib), filter tables, FTS5 index, bodies
      snapshots/public-inspection.json       {"saved_at", "answer"}
      snapshots/agencies.json
      raw/api/, raw/govinfo/                 downloaded windows and issue files (a stopped build resumes)
      DISABLED                               kill switch: every call goes live

`load.py build` makes a new copy folder and switches `manifest.json` to it; it never edits the live
copy. `load.py refresh` updates the live copy in place in short write transactions (readers use the
rollback journal and a read-only mount, as the SAM history copy does).

## Running it

- `load.py --data DIR build` once (about 1.5 hours; full text downloads alongside with `download-text`).
- Hourly: `refresh` (last 120 days of records, new issues' text).
- Nightly: `refresh --full --agencies` (every record again: page views, comment counts, late edits).
- Every 5 minutes: `snapshots`.
- Daily until done: `backfill` (1994-1999 text).

The four schedules are `deploy/origin/federal-register-copy/units/*.{service,timer}` (not installed by
`install-units.sh`/`update.sh`: the hosted Federal Register server is being retired). refresh, full and backfill take turns on `DATA/.writer.lock`
(an hourly refresh that finds the nightly full run holding it for over 10 minutes skips with exit 0;
backfill takes it one document at a time). All commands share one request budget per host
(`DATA/.pacing`), and an HTTP 403 stops the command that got it (exit 75) and makes every command skip that
host for an hour.
- Switch tools on in the origin server's own `federal-register.env`: `FEDERAL_REGISTER_COPY_TOOLS=*`
  (or a comma list), then recreate the `federal-register` container. `FEDERAL_REGISTER_COPY_MODE=shadow`
  answers live and only counts copy matches in `/health`.
- Roll back: `touch DIR/DISABLED` (every call goes live within 5 s), or empty the tool list.
- Parity: `parity.py --copy http://<copy>:8080 --from <date> --to <date> --verbose`.
