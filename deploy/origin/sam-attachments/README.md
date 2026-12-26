# SAM.gov attachments job

`sync.py` extracts text from the attachments of active SAM.gov notices posted in the last 7 days
(PDF with OCR, XFA forms and PDF portfolios, DOCX, DOC, XLSX/XLSM, XLS, PPTX, RTF, text, ZIP; files are read by
their real type, so a renamed old-format file still reads), uploads one gzipped JSON bundle per notice to the R2 bucket
`1102tools-sam-attachments`, and prunes bundles older than 90 days. The SAM.gov Worker serves them
through `get_opportunity` and the Explorer. Old PowerPoint (.ppt), CAD and similar files are listed with a
status that says they were not read.

## Retry queue (since 2026-12-21)

Before, the job never went back to a file it had processed: files cached as empty, unreadable, partly read,
placeholder-only or needing OCR stayed that way until the 90-day prune, and a notice stopped by the 180 s
per-notice limit started again at link 0 every run and was dropped after 7 days. Now, after the newly posted
notices, each run:

1. works out which cached files to read again (`blobs.requeue`): files from an older extractor whose status
   says they were not fully read, or whose text shows an older extractor's gap, and current files whose OCR
   may succeed later (up to 3 tries). Every file stores `extractor_version`; raising `EXTRACTOR_VERSION`
   re-queues not-fully-read files automatically. Older OCR of drawings that reads as noise is relabeled
   `ok_ocr_noisy` in place;
2. once, reads the bundles uploaded before the queue (R2, about 15 minutes a run, oldest posted first) to
   record which files each notice holds (`notice_files`), and queues notices with a stale file or unread links;
   bundles in R2 with no notices row (incomplete notices before 2026-12-21) are adopted or pruned;
3. works the queue (`requeue`, oldest queued first) for up to an hour (`SAM_ATTACHMENTS_QUEUE_BUDGET_SECONDS`),
   asking SAM.gov's public notice, attachment-list and download pages (never the API key) about once a second.
   Links read before are rebuilt from the cache (`notice_links`), so only stale or unread links are downloaded
   and a time-limited notice resumes at its first unread link. A notice leaves the queue when complete,
   archived or deleted on SAM.gov, past 90 days, or after 6 runs in a row with no progress.

Incomplete notices keep a row (`complete = 0`) so they are pruned at 90 days like the rest. `status.json`
reports `queue_pending`, `queue_oldest_days`, `incomplete_notices`, `files_to_reextract`, `bundles_unindexed`,
`coverage_from`, `extractor_version` and `changed_at` (last run that uploaded text; the hosted
`get_opportunity` answer cache keys on it, and `get_data_status` shows the rest under `attachments`).

It runs on the Origin every 4 hours as `sam-attachments-sync.service` (timer
`sam-attachments-sync.timer`, user = the account that owns `/opt/mcp-origin`). `update.sh` keeps
`/opt/mcp-origin/sync/sam-attachments-sync.py` at main's copy of this file and `install-units.sh`
installs and enables the units. Until 2026-12-19 it was a crontab line outside the repo.

Data stays in its folder on the USB disk; the unit reaches it as `/var/lib/sam-attachments`
(`SAM_ATTACHMENTS_DIR`), a link to that folder: `state.sqlite` (blob and notice cache), `.env`
(`SAM_API_KEY`, `SAM_API_KEY_EXPIRES`, `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`; never in the repo),
`status.json`, `sync.lock`.

## Status and alerts

Each run writes `status.json` and R2 `_status.json` (read by `/api/explorer/attachments-status`).
`ok` is false, and the run exits 3 so the unit fails, when:

- the run processed changed notices (new or changed attachment links) but uploaded none of them
  (2026-12-17: S3 began refusing HEAD on the presigned URLs, every link counted as transient, and
  nothing was uploaded for two days while the status said ok);
- the newest `posted_date` among extracted notices is more than 1 day behind (counted from the end
  of that day, UTC, not counting weekends and federal holidays; `SAM_ATTACHMENTS_MAX_POSTED_LAG_DAYS`), whatever
  the cause;
- the 429 circuit breaker tripped or an R2 upload failed;
- the SAM search ended on an empty or short page more than 25 notices before its own total;
- the retry queue had notices due but the run tried none.

A crash writes ok:false too. `last_error` lists every problem; `newest_posted_date`,
`posted_lag_days`, `last_run_changed` and `last_run_s3_head_refused` show why.

Who alerts: the unit's `OnFailure=` starts `origin-copy-check.service` at once (it emails about the
failed unit and about `status.json` ok:false or no run for 9 hours), and the hosted health check
fails on ok:false, on a run older than 12 hours, or on a newest extracted posted date more than
2 days old, not counting weekends and federal holidays.

## Cutover from the crontab (once)

1. Before merging: link the data folder (the one the crontab line names) where the unit expects it:

   ```sh
   dir=$(dirname "$(crontab -l | grep -o '[^ ]*/sam-attachments/sync.py')")
   sudo ln -sfn "$dir" /var/lib/sam-attachments
   ls -l /var/lib/sam-attachments/.env /var/lib/sam-attachments/state.sqlite
   ```

2. Merge. Within a minute `mcp-origin-update` copies the script to
   `/opt/mcp-origin/sync/sam-attachments-sync.py` and installs and enables the timer
   (`systemctl list-timers sam-attachments-sync.timer`).
3. Remove the crontab line, so only the timer runs the job (both take `sync.lock`, so an overlap
   is skipped, not doubled):

   ```sh
   crontab -l > ~/crontab.before-sam-attachments
   crontab -l | grep -v 'sam-attachments/sync.py' | crontab -
   crontab -l
   ```

4. Wait for any crontab run still going to finish (`pgrep -af sam-attachments/sync.py`), then run
   the job once so the status gains the new fields the hosted health check needs:

   ```sh
   sudo systemctl start --no-block sam-attachments-sync.service
   journalctl -u sam-attachments-sync -f
   cat /var/lib/sam-attachments/status.json
   ```

Until step 4 finishes, the hosted health check reports "SAM attachments newest extracted notice
missing freshness date" (the old script does not write it).
