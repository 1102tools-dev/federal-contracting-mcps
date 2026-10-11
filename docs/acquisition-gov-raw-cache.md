# Fast Acquisition.gov re-parse and publish

From a local checkout of this repository, run:

```sh
uv run --frozen --project servers/acquisition-gov-mcp python scripts/reparse_and_publish_acquisition_gov.py
```

The local workstation needs the existing `origin-host` SSH connection and `CLOUDFLARE_D1_TOKEN` or `CLOUDFLARE_API_TOKEN` in its environment. The Origin needs the seeded raw cache at `/var/lib/acquisition-gov-raw`, the isolated source copy at `/var/lib/acquisition-gov-raw/work`, and `/usr/local/bin/uv`. Do not run this during another load or publication.

This command re-extracts every cached resource offline on the Origin, checks that requests and downloads are both zero, and makes a consistent parsed SQLite backup. It copies only that parsed snapshot and timing statistics to the local workstation. The existing local publisher verifies the uploaded rows before switching the current D1 snapshot. A failed parse or transfer stops before publishing; a failed upload leaves the prior hosted snapshot serving.

The Cloudflare token stays local. Cloudflare environment variables are removed from SSH and SCP processes and the Origin parser. Raw PDFs and their URL/hash manifest remain on the Origin. There is no download mode in this command. New or changed PDFs require the separate cached loader; actual download requests retain three-second spacing.

The command prints re-parse and publication timings plus output paths. `--output /absolute/path` retains parsed data and statistics in a chosen local folder; otherwise they remain in a new system temporary folder. Each run uses its own directory beneath `/var/lib/acquisition-gov-raw/output` and does not replace the seed backup or the active local database. These parsed output directories can be removed later when their evidence is no longer needed.

This workflow leaves `/opt/mcp-origin`, its compose configuration and containers, the five Origin serving caches, the Worker serving code, the D1 data shape, and the nightly GitHub Actions loader unchanged. The nightly loader remains the fallback. README and testing.md are unchanged.

## Nightly raw-cache synchronization

On `origin-host`, `acquisition-gov-raw-sync.timer` starts `acquisition-gov-raw-sync.service` every night at 03:30 `America/Chicago`, including daylight-saving changes. The Origin's system timezone remains `Etc/UTC`; the timer explicitly names the user's local timezone. `Persistent=true` catches up a missed run after the timer starts again. The service runs as `james`, who owns `/var/lib/acquisition-gov-raw`, using the isolated source copy and virtual environment beneath its `work` directory. The unit templates are in `deploy/acquisition-gov/cache-sync/`.

The standalone sync command reuses the 1.0.13 loader's downloader and three-second request spacing. It refreshes the FAR Overhaul index and uses conditional requests to retain unchanged PDFs, downloading only new or changed bodies when the origin supports validators. Without validators, downloaded bytes are compared by SHA-256. This nightly operation does not extract PDF text, create a parsed snapshot, or publish to D1. Cloudflare credentials remain locally. Re-parse and publish still use the local command above.

Files are written through temporary files and atomic renames. PDFs removed from the index are retained beneath `/var/lib/acquisition-gov-raw/_removed/`. If the index has fewer than 80% of the previous PDF count, synchronization exits unsuccessfully and does not prune the cache. Do not start synchronization while the initial seed is running; later sync and re-parse commands share a cache lock.

To run a synchronization by hand from a local workstation:

```sh
ssh origin-host 'sudo systemctl start acquisition-gov-raw-sync.service'
```

That command waits for the service to finish. Conditional checks still obey three-second spacing, so a complete nightly sync takes about as long as the original download pass; cached re-parsing remains fast. The timer will not start a second instance while the service is already running.

For a short acceptance check of the index and the first 25 PDFs, run this as the cache owner on the Origin:

```sh
env -u CLOUDFLARE_API_TOKEN -u CLOUDFLARE_D1_TOKEN -u CF_API_TOKEN FEDERAL_API_PACING_DIR=/var/lib/acquisition-gov-raw/pacing /var/lib/acquisition-gov-raw/work/servers/acquisition-gov-mcp/.venv/bin/python /var/lib/acquisition-gov-raw/work/scripts/sync_acquisition_gov_raw_cache.py --raw-cache /var/lib/acquisition-gov-raw --limit 25
```

The limit applies only to that manual check; the timer has no limit and checks the full index nightly. A limited run does not archive removed PDFs. Its status reports the checked sample separately from the full index count.

Read the completed run's status and timer schedule:

```sh
ssh origin-host 'cat /var/lib/acquisition-gov-raw/_sync-status.json'
ssh origin-host 'systemctl list-timers acquisition-gov-raw-sync.timer --no-pager'
ssh origin-host 'journalctl -u acquisition-gov-raw-sync.service -n 30 --no-pager'
```

The status file records `finished_at`, `index_count`, `cached_count`, `added`, `changed`, `removed`, and `errors`. `expected_unavailable` counts every indexed PDF with a recorded non-transient origin HTTP 404/410, even when a limited sample checked none of those URLs. `unavailable_details` lists their URL, HTTP status, reason and `checked_at` time; these links are retried on the next full sync. `checked_unavailable` counts only unavailable indexed PDFs checked in this run. `missing_count` and `missing_details` separately identify unverified, transient or unrecorded resources. The index count equals cached PDFs plus expected unavailable links plus missing resources.

The Origin `work` folder is a source copy, not a Git checkout. `work/SOURCE_COMMIT` records the exact committed sync script revision, which each run includes as `source_commit` in its status. `work/SOURCE_COMMITS.json` additionally identifies the loader revision and deployed component hashes; these components can have different revisions. An absent or malformed marker yields `source_commit=null`, never a guessed revision. A healthy unchanged run has `changed=0` and `errors=0`. A failed run returns a nonzero service exit status; inspect the journal and status file before running the local publisher. The sync command and units are operational scripts outside the Python package, so they do not require another PyPI release.

To rebuild this setup from the tracked files, use the existing seeded cache and isolated `work` layout described above; its virtual environment must contain the dependencies pinned by the deployed package’s `uv.lock` (`uv sync --frozen --project servers/acquisition-gov-mcp`). From a checkout of this repository locally, copy only the sync script and unit templates:

```sh
scp scripts/sync_acquisition_gov_raw_cache.py origin-host:/var/lib/acquisition-gov-raw/work/scripts/
git log -1 --format=%H -- scripts/sync_acquisition_gov_raw_cache.py | ssh origin-host 'cat > /var/lib/acquisition-gov-raw/work/SOURCE_COMMIT' 
scp deploy/acquisition-gov/cache-sync/acquisition-gov-raw-sync.service deploy/acquisition-gov/cache-sync/acquisition-gov-raw-sync.timer origin-host:/tmp/
ssh origin-host 'sudo install -m 0644 /tmp/acquisition-gov-raw-sync.service /etc/systemd/system/acquisition-gov-raw-sync.service && sudo install -m 0644 /tmp/acquisition-gov-raw-sync.timer /etc/systemd/system/acquisition-gov-raw-sync.timer && sudo systemctl daemon-reload && sudo systemctl enable --now acquisition-gov-raw-sync.timer'
```

The cache and isolated source files must be owned by `james`, matching the service's `User` and `Group`. The service writes only beneath `/var/lib/acquisition-gov-raw`, including its separate pacing directory. No credentials, serving configuration, or Cloudflare token are copied by these commands. Install while no seed or sync is running, and use the timer/status checks above to verify the resulting schedule.

The current PDF parser loads bundled OCR models only when it detects letters drawn as vector outlines. This also works in the unchanged nightly GitHub loader because its existing frozen dependency install includes the models. OCR output warns that struck-through wording may remain; consult the official PDF when distinguishing amendments. Ordinary PDF extraction does not initialize OCR.
