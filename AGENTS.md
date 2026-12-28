# Agent notes

## Releasing

- Merging to main deploys the hosted Worker automatically (`.github/workflows/hosted-fast-deploy.yml`, ~2 min). To ship a hosted fix: merge.
- Never push a `<slug>/v*` or `sam-gov-hosted/v*` tag to ship a hosted fix. Tags are for PyPI/registry package releases only and run the long pipeline in the background.
- Bump `SERVER_VERSION` / package versions only for package releases.
- The fast lane covers sam-gov, ecfr and acquisition-gov. usaspending still ships hosted changes only through a `usaspending/v*` tag, because its Worker runs a container image that only `publish-pypi.yml` builds.
- A tag never puts a Worker back: `publish-pypi.yml` and `sam-gov-native-release.yml` skip their hosted deploy when the Worker already runs that commit or a newer one (`scripts/hosted_live_gate.py`), and still publish the package.
- The origin server follows the Worker's `/health` `worker_release_sha` on main (`deploy/origin/update.sh`), but only through commits the owner's key has signed. Right after every merge to main, run `scripts/approve_origin.sh` (lists what is waiting), check that every commit listed is yours, then `scripts/approve_origin.sh COMMIT`. Do it before the next merge and before pushing a release tag: an unsigned commit is never installed there, and the release waits for it.
