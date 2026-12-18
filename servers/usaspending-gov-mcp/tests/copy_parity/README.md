# Copy parity tester

Proves, one endpoint at a time, that the contracts copy returns exactly the JSON that
api.usaspending.gov returns. Every case is sent to both, and the answers are compared field by field.

Not part of pytest (no `test_` files). Needs only Python 3.11+ and `httpx`, e.g. the server's own
virtualenv.

## Files

- `cases.json`: the cases. Each has `id`, `endpoint`, `method`, `path`, `params`, `body`,
  `sort_field` (the field the rows are sorted by), `expect` (`answer` or `pass`), `needs_recent`
  (true when the answer depends on FY2024+ data or on the whole archive) and, for cases built from
  stored identifiers, `recency_unverified`.
- `build_cases.py`: writes `cases.json`. Request bodies mirror what the MCP tools send; if a tool's
  payload changes in `server.py` / `constants.py`, change the mirror at the top of the file and
  rebuild. By default it makes no live calls and uses real identifiers already seen on the live API
  (the repo's live tests and the OASIS IDV). `--seed-live` instead runs six seed searches (one call
  every 2 s) and takes FY2008-FY2023 awards not modified after FY2023.
- `run_parity.py`: the harness.

## Run

```bash
PY=servers/usaspending-gov-mcp/.venv/bin/python
cd servers/usaspending-gov-mcp/tests/copy_parity
$PY -I run_parity.py --copy-url http://127.0.0.1:8090 --skip-recent --out results.json
$PY -I run_parity.py --copy-url http://127.0.0.1:8090 --only transactions/ --limit 5
$PY -I run_parity.py --copy-url http://127.0.0.1:8090 --case sba_piid_0001_contract
$PY -I run_parity.py --copy-url http://127.0.0.1:8090 --no-live --limit 20   # copy only
```

Options: `--only <endpoint substring>` (repeatable), `--case <id>` (repeatable), `--limit N`,
`--skip-recent`, `--ignore-agency-ids`, `--copy-through YYYY-MM-DD` (only used to annotate
mismatches), `--no-live` (call only the copy; nothing is compared), `--out FILE`. Exit code: 0 when
every case is OK, 1 when any case failed, 2 when the run stopped on a live 403.

Live calls are paced to at most one every 2 seconds (the live API's rate limit is shared with the
hosted servers), so the ~260 cases take 10 to 20 minutes. A live 5xx or timeout is retried once
after 10 s. A live 403 is an edge block: the run stops at once and writes partial results. Do not
rerun until the block has cleared.

## Comparison rules

A case matches when, after ignoring `internal_id`, numeric (or null) `id` / `award_id` /
`parent_award_id`, `page_metadata.last_record_unique_id`, and (with `--ignore-agency-ids`)
`awarding_agency_id` / `funding_agency_id`:

- every object has the same keys in the same order, and every value has the same JSON type;
- strings are exactly equal; numbers are equal within 0.005; `last_record_sort_value` is compared
  as a string;
- lists are in the same order, except that in `results` consecutive rows with the same value of the
  case's `sort_field` may come in any order among themselves (compared as a multiset);
- top-level `messages` are equal.

If the copy answers and the first comparison fails, the live call is repeated once (the data may have
changed) before the case is marked failed. Cases the copy passes make no live call.

## Reading results

`results.json` has one entry per case; `results.md` (same name, `.md`) is the summary also printed to
stdout. Statuses:

| Status | Meaning | OK? |
|---|---|---|
| `MATCH` | Copy answer equals live | yes |
| `PASS-THROUGH` | Copy declined (`pass_reason`) | yes only when the case has `"expect": "pass"` |
| `MISMATCH` | Answers differ: `diffs` lists the first 5 differing JSON paths with live and copy values, `diff_count` the total | no |
| `COPY_ERROR` | Copy service unreachable or replied badly; `live_status` shows the live side still works | no |
| `LIVE_ERROR` | Live API failed after one retry | no |
| `NOT_COMPARED` | `--no-live` run and the copy answered | no |

`live_rows_after_copy_cutoff` on a mismatch counts live rows last modified (or acted on) after the
copy's data date: those rows cannot match a copy that stops there, so look at the other differences
first. The summary's "top differing fields" collapses list indexes (`results[].Award Amount`) so the
same cause shows as one line.

## TODO

- The current `cases.json` was built without live calls (the live API was blocking this address with
  403 when it was written). Filter-based cases (searches, counts, spending over time / by category /
  by transaction) are complete. Identifier-based cases (`transactions/`, `idvs/awards/`,
  `idvs/activity/`, exact PIID lookups) use 30 stored contract ids and 11 IDV ids, most of them
  awarded or modified after FY2023, so most are `needs_recent` and their recency is unverified.
  When the block clears, run `build_cases.py --seed-live` to replace them with FY2008-FY2023 awards.
- Only one recipient UEI is stored, so `search/spending_by_transaction/` has 25 cases instead of ~30
  until a live rebuild adds more.
- Two stored IDVs (`W91QUZ06D0010`, `W52P1J05D0003`) may have base awards before FY2007, which the
  copy does not hold.
