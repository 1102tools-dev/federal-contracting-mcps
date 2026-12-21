# Unified MCP releases

A versioned GitHub release builds the Python packages and the eight hosted MCP
services selected by its release scope from the same canonical checkout.

**Hosted fixes no longer need a tag.** Every merge to main deploys the sam-gov,
ecfr and acquisition-gov Workers whose inputs changed
(`.github/workflows/hosted-fast-deploy.yml`, about two minutes: `npm run check`,
deploy, a 60-second `/health` check, rollback on failure), and the origin server
follows the Worker's `worker_release_sha` on main. A release tag still runs the
full pipeline below for PyPI and the MCP registry, and skips its hosted deploy
when the Worker already runs that commit or a newer one
(`scripts/hosted_live_gate.py`). usaspending, whose Worker runs a per-release
container image, still ships hosted changes only from a release tag.

```text
release tag -> shared tests + package tests + hosted image/contract checks
                 -> published-version guard for all nine packages
                 -> Cloudflare hosted services -> live verification (hosted scopes)
                 -> PyPI packages -> verify published wheels
                 -> MCP registry
                 -> final release and destination summary
```

The static 1102tools website has its own repository and deployment. This workflow
does not publish website content or submit directory listings.

## Source and release rules

- `servers/` is the source for both local packages and hosted services.
- `deploy/services.json` lists the eight hosted services, package paths, existing
  application names, endpoints, and tool counts. Other packages only go to PyPI.
- `deploy/<service>/` owns the Worker wrapper, frozen container build, and npm lock.
- Keep the existing `publish-pypi.yml` filename: PyPI Trusted Publishers refer to it.
- Patch package versions, manifests, and Docker install pins for changed packages.
  `scripts/validate_versions.py` checks internal version consistency. Before any
  deployment, `scripts/check_published_version.py` compares each built wheel
  against the same version on PyPI: installed payload, dependency/Python metadata,
  extras, entry points, and wheel compatibility must match. Changed packages must
  use a new version above the latest PyPI release. Unchanged packages may be
  skipped safely. ZIP timestamps, builder metadata, and README prose do not force
  a bump. This compares declared package dependencies, not hosted lockfile pins.
  PyPI outages, missing artifacts for an existing version, yanked matching wheels,
  or checksum failures stop release. The guard is repeated after publication with
  `--require-published`, including skipped versions, to check actual PyPI contents.
- Push a new `v*` tag only after review and tests. Manual workflow dispatch on a tag
  supports retries. Never overlap a legacy release with the first unified release.
- The workflow serializes unified production releases. Cloudflare deployment and
  live verification must succeed for every service in the release (all eight for
  a `v*` tag, one for a hosted scoped tag) before PyPI starts. The package-only
  SAM scope deliberately skips hosted jobs and Cloudflare credentials; package
  and shared safety checks must still succeed before publication.
  A partial failure is reported as a failed release.
  It is not a transaction, and PyPI versions cannot be overwritten or rolled back.

## Credentials and first activation

The `cloudflare-production` GitHub environment needs an encrypted Actions secret
named `CLOUDFLARE_API_TOKEN`. GitHub's hosted runners cannot read a local credential store.
Use a dedicated Cloudflare account token with Account Settings Read, Workers
Scripts Write, and Workers Containers Write for account
`846d3e41e48446abcd3570c0959f9fb5`, plus Zone Read and Workers Routes Write scoped
to the `1102tools.com` zone. The read-only preflight verifies container-list
access, not every deployment permission. For releases with a hosted scope, successful deployment and live
verification are enforced gates before PyPI upload. The SAM Python-only scope
requires the documented successful package checks and legitimate hosted-job skips.
Do not copy the broader interactive credential store token into CI, log credentials, or
commit them. PyPI continues using OIDC Trusted Publishing, without a PyPI API key.
The existing `mcp-registry-publish` environment retains its own registry secret.

Configure the credential before merging this change and triggering its first
release. Finish or explicitly cancel the older PyPI-only release first; its
workflow snapshot cannot gain the new Cloudflare job from a later commit.
The first release should be a new tag, not a rewrite of an existing public tag.

## Published ChatGPT metadata

The five original baseline `tools-contract.json` files were captured from the live hosted
endpoints; GSA Per Diem and Regulations.gov baselines were generated from source at their first hosted release (v1.0.32). The GSA Per Diem baseline was regenerated for 1.1.0 (bundled data, `openWorldHint`, no instructions) with `uv run --python 3.12 --frozen --project servers/gsa-perdiem-mcp python scripts/check_hosted_contract.py gsa-perdiem --write` (Python 3.13+ strips docstring indentation, so always regenerate under 3.12); review the diff before committing any regenerated baseline. The Regulations.gov baseline was regenerated the same way for 2.0.0, when `open_comment_periods` and `far_case_history` gained `page_size` and `page_number`. Source and built-container checks must match them exactly, including
tool names, descriptions, schemas, annotations, and metadata. Containers use
Python 3.12, matching the currently hosted runtime; newer Python versions can
format docstrings differently. No server instructions are currently published;
the transport check also rejects unexpected instructions.

For a compatible backend fix, deploy to the same existing endpoint. Review and
approve intentional tool-description, schema or annotation changes in the PR,
then regenerate the baseline under Python 3.12 and inspect the exact diff. Do not
regenerate baselines merely to make the check pass. Keep the backend compatible
with the previously published definition while directory checks run.

OpenAI's current continuous review automatically scans changed tool definitions
and replaces each published definition after its checks pass. Tool-description
corrections do not require a new plugin version or manual directory republication.
Changes to submitted plugin information or imported skills still require a new
draft; changing an origin requires a new plugin. Existing endpoint identities,
tool names and input schemas are preserved by the October 10 description fixes.
See the official
[OpenAI maintenance rules](https://developers.openai.com/plugins/deploy/app-review#how-published-mcp-metadata-versions-work)
(verified October 10, 2026).

## Verification and recovery

Each image is built once and passed as an artifact to deployment. Its health
response reports the release commit. During rollout, the verifier waits within its bounded deadline until both the health commit and initialize package version match the expected release; health alone does not establish readiness. After rollout, the pipeline verifies that
commit, package version, full tool list, and a representative tool call repeated
three times (plus service-specific checks: the publisher-key mode for the two
operator-keyed services, a live city lookup for GSA Per Diem, and compacted
search results for Regulations.gov). The overall release requires successful PyPI and registry jobs and, for hosted
scopes, successful Cloudflare jobs. The SAM Python-only scope permits only the
expected hosted-job skips; failures or cancellations do not qualify.

Between releases, `.github/workflows/hosted-health.yml` runs
`scripts/check_hosted_health.py` every 30 minutes against every hosted service
(health, initialize, one upstream tool call, publisher-key mode). For GSA Per
Diem, whose representative ZIP lookup uses bundled files, each run also makes
one GSA API city lookup, rotating through a list longer than the 24-hour
response cache. That makes a real GSA call very likely but not guaranteed (a
user may have requested the same city recently), so a revoked publisher key
(HTTP 403, reported as `UpstreamKeyRejected`) or an exhausted rate limit (HTTP
429, `UpstreamRateLimited`) normally fails the next run, and fails any run whose
city is not already cached. It opens one issue while anything fails
and closes it when all services pass again. Each failure gets a one-line
headline that says what broke and whether it is our service or the government
API behind it (`UpstreamDown` for an upstream HTTP 5xx or timeout). GitHub
emails every failed run, so this and the scheduled SAM.gov and Acquisition.gov
loads never fail a run by themselves (job-level `continue-on-error`);
`.github/workflows/outage-alert.yml` (`scripts/outage_alert.py`) fails it only
to alert, through a job named with the headline or with the failed step and its
error line: when a problem starts, then 30 minutes, 1, 2, 5 and 12 hours apart
and daily after that, at once for a newly failing part, and one all-clear on
recovery. Run it
locally with `python3 scripts/check_hosted_health.py [slug ...]` (Python 3.11+).

If Cloudflare deployment or verification fails, PyPI and registry publication
are skipped. Inspect the failed service and rerun failed jobs on the same tag.
If PyPI or registry publication fails afterward, hosted services may already
serve the new release; retry the failed publication jobs. Existing PyPI versions
are skipped only after the content guard has passed, and checked again afterward.
Do not overwrite a published version. A successful Cloudflare deployment does
not make the two destinations transactional.
Do not mark the release synchronized based only on a successful upload or health
check. Do not remove or rename a Worker, Container application, or endpoint to
work around a failed deployment.

For a broken production deployment, restore the last known-good Worker and its
Container image together. The preferred path keeps them in sync: dispatch this
workflow on the service's previous release tag (for example
`gsa-perdiem/v1.1.0`) with `services` set to that slug. It rebuilds that commit's
image and Worker and redeploys both; PyPI (`skip-existing`) and the registry
(duplicate versions are skipped) do not change. The deploy job also uploads the
prior Worker deployment list and Container description as the `previous-<slug>`
artifact (kept 30 days) for manual recovery. Wrangler's Worker rollback alone
must not be assumed to roll back the Container image. Preserve the existing
singleton application and rate-limit settings. Rolling back past a release that
changed tool metadata also rolls back reviewed directory metadata. Never attempt
to undo a PyPI publication by overwriting a package version; ship a corrective
patch.

## Current public backends and data acceptance

Production routing must be verified separately from retained image/application configuration. SAM.gov, BLS OEWS and GSA Per Diem serve native Worker implementations; Per Diem reads its atomically loaded D1 snapshot. The five configured Origins are USAspending, eCFR, Federal Register, GSA CALC+ and Regulations.gov. For each origin, final acceptance requires actual public GET and POST origin headers, matching release SHA and initialization version, and direct physical-container evidence. Unchanged services keep their own verified release identities.

For Per Diem, changes to bundled geography require the automatic D1 loader as well as the native code release. Verify the active release/part IDs, complete flag and actual row count in production D1, then rerun the original lookup and estimate against the public endpoint. A successful image build or retained container application is not proof that public requests use that container. Bundled ZIP, state, M&IE and city-plus-county lookups, estimates and comparisons require no caller API key for available fiscal years; city-only/API and unbundled-year workflows require one locally. The older container deployment description below records that compatibility path, rather than the active native Per Diem route.

## Operator-keyed services

### Retained container compatibility path

The following describes the container implementations. Regulations.gov remains on its configured Origin; GSA Per Diem currently uses the native route described above.

GSA Per Diem and Regulations.gov call api.data.gov with a key held by 1102tools, one key per service. Each key is stored as a Worker secret (`PERDIEM_API_KEY` on `gsa-perdiem-mcp`, `REGULATIONS_GOV_API_KEY` on `regulations-gov-mcp`) and passed to the container at start. Secrets persist across deploys; rotate one with `wrangler secret put <NAME> --name <worker>` (a running container keeps the old value until it restarts, which happens after two idle minutes or on the next deploy). Both images set a hosted flag (`PERDIEM_HOSTED=1`, `REGULATIONS_HOSTED=1`): the server refuses to start without its key rather than serving without it (neither server has a DEMO_KEY fallback), and reports `hosted_publisher_key`, which release verification and the health check both require. The servers cap upstream calls at 950 per rolling hour, and hosted containers cache identical responses in memory (up to a day for Per Diem; 15 minutes and 24 MiB for Regulations.gov; the cache is lost when an idle container sleeps), so release verification's repeated call reaches upstream once per key.

BLS OEWS (1.1.0) has no key and makes no upstream call: every tool answers from the current OEWS release bundled in the image (`servers/bls-oews-mcp/src/bls_oews_mcp/data/`). Its image sets `BLS_HOSTED=1`, so the server refuses to start if the bundled database is missing or does not match its manifest, and release verification and the health check require results sourced from `bundled_bls_oews_files`. The weekly `data-refresh.yml` workflow releases new BLS data on its own: when BLS publishes changed files it rebuilds with `scripts/build_oews_db.py`, runs the offline suite and the live parity test, commits a patch version to main, tags it, and runs this release workflow. Any failure opens an issue and ships nothing. It was created on 2026-09-26 with `scripts/first_deploy_hosted.sh bls-oews`, the one-time manual first deploy for a new service (CI only redeploys services already in `deploy/services.json`).

From 1.1.0, GSA Per Diem answers ZIP, state, and M&IE lookups for bundled fiscal years from GSA's published files in the image (`servers/gsa-perdiem-mcp/src/gsa_perdiem_mcp/data/`); city-only/API lookups and unbundled years use the key; current bundled city-plus-county lookups, estimates and comparisons also work without a caller key. Its release verification therefore adds one live `lookup_city_perdiem` call. The weekly `data-refresh.yml` workflow refreshes the bundled data on its own when GSA posts a new fiscal year (`scripts/discover_sources.py` reads GSA's files page into `scripts/sources.json`) or replaces a file: it rebuilds with `scripts/build_snapshot.py`, runs the offline suite and the live parity tests (using `PERDIEM_API_KEY` from the `data-refresh` environment), commits a patch version to main, tags it, and runs this release workflow. Any failure opens an issue and ships nothing.

## Releasing one service

A `v*` tag push (for example `v1.0.33`) releases every package and hosted service. A scoped tag `<slug>/v<version>` (for example `gsa-perdiem/v1.1.0`, slugs from `deploy/services.json`) releases only that service and its package. A manual dispatch on a release tag can also set `services` to comma-separated slugs. `scripts/release_plan.py` scopes the build, deploy, PyPI, and registry jobs; unrelated services are not rebuilt or redeployed.

`sam-gov/v<version>` selects only `sam-gov-mcp` and its Python registry manifest.
Use the Python package version, not the separately versioned native opportunities
mirror. This scope preserves the existing Trusted Publisher workflow and does
not deploy the native SAM mirror or any other service. An empty hosted matrix
must produce skipped hosted build, Cloudflare access and deployment jobs;
failed, canceled or unexpectedly skipped safety/package jobs prevent publication.
The production concurrency group retains `cancel-in-progress: false`. Wait for
each release to finish before pushing the next scoped tag.

### Native SAM mirror releases

The native opportunities mirror has its own runtime version and four-tool
contract. A native correction does not require republishing the unchanged
Python package. From `deploy/sam-gov` at the reviewed merge commit, use the
existing production command with that immutable source identity:

```sh
npm run deploy -- --var RELEASE_SHA:<reviewed-merge-sha>
```

Verify actual public health, initialization, tool definitions, original content
questions and the active D1 snapshot. A catalog-only correction needs no data
reload. Preserve names, compatible schemas and annotations; no manual directory
republication is required. Record directory/client propagation separately if
it was observed.

Record frozen release tests and fresh published-package tests as separate
lanes, including their actual Python/SDK versions, failures and optional skips.
Collected case counts establish inventory, not passing coverage. Keep source
limitations and caller exclusions separate from confirmed content defects.


## Historical October 10 Round6 verification checkpoint

The four reviewed scoped releases completed serially: USAspending1.0.22 at `d7154fd26f985cee55ff0db3617d4ce587844446`, then CALC1.0.17, Federal Register1.0.15 and eCFR1.1.8 at `881bad8f1e46f67dbd6bfe4fab95636b7cccb8dd`. Each completed13 successful jobs; actual current remote tag targets match the workflow SHAs. The workflow retains global `mcp-production-release` concurrency with `cancel-in-progress: false`; subsequent tags were pushed only after prior completion. Documentation commits do not replace immutable runtime identities.

Actual current public contracts passed all eight services/112 tools; all five Origin services passed45 checks. Origin evidence comprises public HTTPS GET health/POST initialize with backend headers, direct-origin HTTPS GET health, and authenticated SSH container-local HTTP health/initialize. Direct-origin HTTPS POST is not claimed. All16 official wheel/sdist artifacts passed downloaded SHA256/size/non-yanked checks. Full owner content acceptance and actual website publication passed; served shared documentation and final closure remain separate gates. Website source7c910eaf and snapshot81ed741f published through Pages04a6fab9, with49public assets/two configuration/four copy checks plus actual browser verification passed.

The next authorized phase resolves the retained fresh SDK2.3 USAspending855, Federal Register60 and Per Diem16 failures after Round6 closes. Then exactly one final federal-contracting content round fixes/releases P0–P2 findings and stops. Acquisition.gov remains excluded; no additional audit loop is required by the current goal. See the [dated release record](releases/2026-10-10-content-audit.md) for current acceptance and source qualifications.


## October 10 SDK correction checkpoint

Round6 is closed. The subsequent reviewed SDK correction releases completed serially, with13 successful jobs each: GSA Per Diem1.2.5 and Federal Register1.0.16 at `cde5b0bc87c937b13483f26296fe0e944f24aff5`, then USAspending1.0.23 at `ac050ab90808dda721ed4c58df09e5c79f6b16af`. The workflow retains `mcp-production-release` concurrency and `cancel-in-progress: false`. Documentation-only merges preserve these immutable runtime identities.

Fresh official PyPI installations with SDK2.3 pass321/190/1943 tests respectively, with267/105/379 explicitly skipped; all855 prior USAspending failed IDs execute and pass. Its default suite includes incidental source calls, so this is not an entirely offline or full optional-live run. Repository inventory6121 includes5866 eight-server cases and255 passive Acquisition cases; collection is not execution. Current public112-tool contracts, all-five Origin45checks and actual Cloudflare production release identities pass. Fresh read-only Per Diem D1 acceptance confirms unchanged complete data and zero writes; no reload is needed. Website source e05bbecd and snapshot8c62827 published through Pages88b1b1d9;49 assets/two configuration/four copy checks and actual browser verification pass. Coordinator-documentation and evidence closure remain pending.

After SDK closure, exactly one final federal-contracting content round will fix and release confirmed P0–P2 findings, then stop. No additional round is authorized. Acquisition.gov remains excluded. The dated release record distinguishes original questions, actual published acceptance, skipped checks and source limitations.


## Current final content-round checkpoint

The Round 6 and SDK correction campaigns have completed independent evidence closure. All eight owners completed the final Round 7 federal-contracting content audit, independent content/source review, exact-head CI and documentation-only merges PRs186–193. They found zero new confirmed P0–P3 defects and changed no runtime, package version, test or data. USAspending's 142 distinct combinations across all 55 tools include 132 new inputs and ten controls; its 151 attempts per lane include two excluded collector calls and retained initial failures followed by four successful exact recoveries. Source and successful recovery acceptance remain distinct from first-attempt success. No subsequent content round is authorized.

The independently checked inventory is 6,121 collected product cases, including 5,866 for the eight goal servers and 255 passive Acquisition cases. Collection establishes inventory, not execution. USAspending's 1,943 passed / 379 skipped / 2,322 collected suite is retained actual SDK-campaign execution, not a new Round 7 suite run. Fresh read-only Per Diem D1 acceptance confirms 43,665 places, eight complete active parts and zero writes; no corrective reload is needed. Historical SDK release jobs preserve immutable package sources and are not new Round 7 publication jobs.

Website source PR10 merged at `f495a06` and deployment PR12 at `119580b8`; Pages `cb97d213` is published. All 49 public assets, two configurations, four copy checks and actual browser verification pass. Final destination applicability, collection, ledger and selected data acceptance passed. The final coordinator-document merge, nineteen served files and external immutable closure receipts are verified separately. No new runtime release or data reload was required. The final content round is complete; no Round 8 follows. See the [dated record](releases/2026-10-10-content-audit.md) for measured owner coverage, current versions, source bounds and final acceptance.
