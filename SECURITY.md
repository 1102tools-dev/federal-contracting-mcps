# Security Policy

1102tools is an independent, MIT-licensed open-source project maintained by James Jenrette. Every MCP server implementation, Cloudflare Worker, data loader, and CI workflow is public in this repository so security teams can audit the exact code running in production.

## Reporting a Vulnerability

Please report security issues privately using **[GitHub Security Advisories](https://github.com/1102tools-dev/federal-contracting-mcps/security/advisories/new)** on this repository rather than opening a public issue.

Include:
- The affected server, endpoint, or file path
- Steps to reproduce or a minimal payload
- Expected vs. observed impact

## Data Boundary & Threat Model

- **Public federal data only:** Every server reads public U.S. government records. Four are hosted and maintained: SAM.gov, USAspending, eCFR and Acquisition.gov. The GSA CALC+, BLS OEWS, GSA Per Diem, Federal Register and Regulations.gov packages still run locally but are no longer maintained. There are no user accounts, passwords, or private tenant databases.
- **No query, payload, or IP logging:** On hosted Cloudflare Workers, operational telemetry in [`deploy/shared/edge.ts`](deploy/shared/edge.ts) (`logToolCall`) records only `{service, tool, client, status, result, ms, param_names}`. Search terms, parameter values, tool results, user IDs, and IP addresses are never stored.
- **Data-mirror isolation:** Hosted SAM.gov, Acquisition.gov, and current-text eCFR lookups answer from 1102tools' own scheduled copies (active SAM.gov notices in Cloudflare D1, the rest on the 1102tools origin server) rather than forwarding live requests to agency APIs.
- **Email alerts exception:** For users who opt into daily SAM.gov Explorer email alerts, `ALERTS_DB` stores only the email address and chosen search filters; unsubscribing deletes both (bounced/complaint addresses are retained only as a suppression hash/record so they are never emailed again).
- **CUI & sensitive prompts:** Whether CUI or proprietary data can enter an AI chat is governed by the user's AI client and organizational policy. For zero traffic to pass through 1102tools infrastructure, use the **Local** PyPI packages via `uvx` — every package runs 100% locally.

## Supply Chain & Release Provenance

- **No manual laptop publishes:** Every PyPI package and hosted Cloudflare Worker is built, tested, and deployed directly from public GitHub Actions ([`.github/workflows/publish-pypi.yml`](.github/workflows/publish-pypi.yml) and [`sam-gov-native-release.yml`](.github/workflows/sam-gov-native-release.yml)).
- **PyPI Trusted Publishing (OIDC):** Packages publish via `id-token: write` and `pypa/gh-action-pypi-publish` with no long-lived PyPI API tokens.
- **SHA-pinned CI actions & locked installs:** Release and test workflows pin third-party GitHub Actions to full commit SHAs and install Worker dependencies with `npm ci --ignore-scripts`.
- **Post-deploy verification:** [`scripts/verify_hosted_release.py`](scripts/verify_hosted_release.py) verifies the deployed `release_sha`, exact package version, `tools-contract.json` schema parity, publisher key mode, and live upstream lookups on every hosted release.

## Runtime Hardening

Verifiable in [`deploy/shared/edge.ts`](deploy/shared/edge.ts), [`deploy/`](deploy/), and [`servers/`](servers/):
- Streaming byte-bounded request and response readers (`readBounded`, `readResponseBounded`) to prevent Worker isolate OOMs on chunked or oversized payloads
- Protocol-versioned, fail-closed edge caching (`withEdgeCache`) that bypasses cache on degraded, partial, or mid-write responses
- Central header sanitization (`sanitizeForwardHeaders`) and constant-time secret verification (`isAuthenticatedMonitor`)
- Coordinated upstream rate-limit budgets and `Retry-After` cooldowns via Durable Objects across origin-to-container failover
- Strict input schemas (`extra="forbid"`), bounded pagination, allowlisted upstream URL path segments, parameterized SQL/FTS5 queries, and linear-time pattern matching
- Automated regression suites (6,000+ offline tests), daily CI runs against the newest upstream MCP SDK, and 30-minute live production health checks
