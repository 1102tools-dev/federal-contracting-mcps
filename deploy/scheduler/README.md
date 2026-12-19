# Load scheduler

This Cloudflare Worker has only a scheduled handler: no route, workers.dev address, preview URL, or fetch handler. It is the sole cron driver for the scheduled GitHub Actions workflows below (redundant GitHub `on.schedule` triggers were removed so workflows do not duplicate or cancel each other); the loaders retain their existing concurrency groups, change-only imports, cost caps and locks.

| Workflow | Cloudflare cron (UTC) | Central time | Notes |
| --- | --- | --- | --- |
| SAM opportunities | `15 */2 * * *` | Every two hours at :15 (odd hours CDT, even hours CST) | |
| SAM public entities/exclusions | `15 */4 * * *` | Every four hours at :15 (03/07/11/15/19/23 CDT; 02/06/10/14/18/22 CST) | |
| SAM public post-publication check | `10 10 * * *`, `10 11 * * *` | 05:10 CDT / 05:10 CST | DST-gated to `America/Chicago` hour 05 so only one of the two UTC crons dispatches each day |
| Hosted health | `7,37 * * * *` | Every hour at :07 and :37 | |

Acquisition.gov, eCFR, BLS OEWS and GSA Per Diem copies refresh on the origin server itself (`deploy/origin/*copy-sync*` timers), so they have no cron here. The live Worker's schedules must be exactly these five; check with `GET /accounts/{account}/workers/scripts/1102tools-scheduler/schedules` after a deploy.

Before dispatch, the Worker checks for queued, in-progress, requested, waiting and pending runs. An active run or an unreadable status response prevents dispatch. The workflow concurrency controls protect the remaining race between checking and dispatching.

The sole secret is `GITHUB_DISPATCH_TOKEN`, an existing fine-grained GitHub token restricted to Actions read/write on `1102tools-dev/federal-contracting-mcps`. Supply it through the existing local credential store item directly to Wrangler stdin. Never place its value in a file, command argument or log. Production configuration declares it required; ordinary deployment preserves existing secret bindings.

Logs contain only workflow filenames and HTTP status codes. A `0` status indicates a missing credential, transport failure or malformed status response. The final POST normally returns `204`; GET checks normally return `200`. Fatal auth, dispatch, parse, or transport failures throw a redacted error (containing only the workflow filename and HTTP status/reason, never a response body, header, credential, or raw exception message) so Cloudflare Workers records the scheduled failure instead of succeeding silently. Hosted health retains its own alerting.

Run `npm ci`, `npm test`, `npm run check` and `npm run dry-run`. Deploy with `npm run deploy`; deploy and secret-management operations require the existing Cloudflare credentials. This Worker never reads or writes D1.
