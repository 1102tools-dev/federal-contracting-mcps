# Fast Acquisition.gov re-parse and publish

From a local checkout of this repository, run:

```sh
uv run --frozen --project servers/acquisition-gov-mcp python scripts/reparse_and_publish_acquisition_gov.py
```

The local workstation needs the existing `origin-host` SSH connection and `CLOUDFLARE_D1_TOKEN` or `CLOUDFLARE_API_TOKEN` in its environment. The Origin needs the seeded raw cache at `/var/lib/acquisition-gov-raw`, the isolated source copy at `/var/lib/acquisition-gov-raw/work` (used only by this command), and `/usr/local/bin/uv`. Do not run this during another load or publication.

This command re-extracts every cached resource offline on the Origin, checks that requests and downloads are both zero, and makes a consistent parsed SQLite backup. It copies only that parsed snapshot and timing statistics to the local workstation. The existing local publisher verifies the uploaded rows before switching the current D1 snapshot. A failed parse or transfer stops before publishing; a failed upload leaves the prior hosted snapshot serving.

The Cloudflare token stays local. Cloudflare environment variables are removed from SSH and SCP processes and the Origin parser. Raw PDFs and their URL/hash manifest remain on the Origin. There is no download mode in this command. New or changed PDFs require the separate cached loader; actual download requests retain three-second spacing.

The command prints re-parse and publication timings plus output paths. `--output /absolute/path` retains parsed data and statistics in a chosen local folder; otherwise they remain in a new system temporary folder. Each run uses its own directory beneath `/var/lib/acquisition-gov-raw/output` and does not replace the seed backup or the active local database. These parsed output directories can be removed later when their evidence is no longer needed.

This workflow leaves `/opt/mcp-origin`, its compose configuration and containers, the five Origin serving caches, the Worker serving code, the D1 data shape, and the nightly GitHub Actions loader unchanged. The nightly loader remains the fallback. README and testing.md are unchanged.

## Weekly raw-cache synchronization

On the origin server, `acquisition-gov-raw-sync.timer` starts `acquisition-gov-raw-sync.service` every Sunday at 06:30 UTC (`Persistent=true` catches up a missed run). The service runs `deploy/origin/copy-sync.sh acquisition-gov-raw`, which stages `scripts/sync_acquisition_gov_raw_cache.py`, the loader and the `acquisition-gov-mcp` package from the commit the acquisition-gov container runs (the same source as the copy syncs, kept current by `update.sh`; see `deploy/origin/copy-src.sh`) into `/var/lib/acquisition-gov-raw/src`, writes that commit to `src/SOURCE_COMMIT` (reported as `source_commit` in the status), and runs it with its own virtual environment in `/var/lib/acquisition-gov-raw/venv`. The old frozen `work/` folder is no longer used by the unit; `reparse_and_publish_acquisition_gov.py` still uses it. The units are `deploy/origin/acquisition-gov-raw-sync.{service,timer}`, installed by `deploy/origin/install-units.sh` (which sets `User`/`Group` to the account that owns `/opt/mcp-origin`).

The sync uses the loader's allowlisted, bounded conditional downloader. It refreshes the FAR Overhaul index and uses conditional requests to retain unchanged PDFs, downloading only new or changed bodies when the origin supports validators. Without validators, downloaded bytes are compared by SHA-256. It does not extract PDF text, create a parsed snapshot, or publish to D1.

It shares one request budget toward www.acquisition.gov with the daily copy refresh (`copy-sync@acquisition-gov`, 09:40 UTC): both set `FEDERAL_API_PACING_DIR=/var/lib/acquisition-gov-copy/pacing`, the package's cross-process pacer, and the schedules do not overlap. The copy refresh reads this cache: when the parser version stored with the copy's current snapshot differs from the loader's, it re-parses every PDF offline from the cache (`--raw-cache /var/lib/acquisition-gov-raw --reparse`) before its normal pass, and falls back to `--full` if the cache cannot serve the re-parse.

Files are written through temporary files and atomic renames. PDFs removed from the index are retained beneath `/var/lib/acquisition-gov-raw/_removed/`. If the index has fewer than 80% of the previous PDF count, synchronization exits unsuccessfully and does not prune the cache. Sync and re-parse commands share a cache lock.

To run a synchronization by hand:

```sh
ssh origin-host 'sudo systemctl start acquisition-gov-raw-sync.service'
```

Read the completed run's status and timer schedule:

```sh
ssh origin-host 'cat /var/lib/acquisition-gov-raw/_sync-status.json'
ssh origin-host 'systemctl list-timers acquisition-gov-raw-sync.timer --no-pager'
ssh origin-host 'journalctl -u acquisition-gov-raw-sync.service -n 30 --no-pager'
```

The status file records `finished_at`, `index_count`, `cached_count`, `added`, `changed`, `removed`, and `errors`. `expected_unavailable` counts every indexed PDF with a recorded non-transient origin HTTP 404/410. `unavailable_details` lists their URL, HTTP status, reason and `checked_at` time; these links are retried on the next full sync. `missing_count` and `missing_details` separately identify unverified, transient or unrecorded resources. The index count equals cached PDFs plus expected unavailable links plus missing resources. A healthy unchanged run has `changed=0` and `errors=0`; a failed run returns a nonzero exit status (origin-copy-check alarms on the failed unit).

The current PDF parser flags important letters drawn as vector outlines when they cannot be extracted. Affected pages explain the limitation and point to the official PDF; OCR recovery was deferred after unstable Origin timing tests. Ordinary extraction and the nightly GitHub workflow retain their existing dependencies.
