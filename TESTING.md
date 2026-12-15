# Testing & Verification

This repository runs over **6,000 automated offline tests** across nine local Python MCP packages (`servers/`), their Cloudflare Workers (`deploy/`), shared edge and pacing layers (`deploy/shared/`, `shared/`), and data loaders (`scripts/`, `tests/`).

## Verification layers

- **Offline regression suites:** Deterministic Python (`pytest`) and Cloudflare Worker (`node --test` against in-memory SQLite and mock R2/Cache/Durable Object bindings) tests run on every change without touching live government APIs.
- **Schema contract parity:** Each hosted Worker pins `tools-contract.json` and verifies exact tool names, descriptions, and parameter schemas against its local Python server (`scripts/check_hosted_contract.py`).
- **Daily CI against the newest MCP SDK:** Automated workflows run offline suites against current MCP SDK releases so upstream SDK changes do not silently mask tool errors.
- **Live health checks (every 30 minutes):** `scripts/check_hosted_health.py` checks `/health`, deployed `release_sha`, data freshness, and live tool lookups across all nine hosted endpoints.
- **Adversarial audits & outage simulation:** Periodic read-only P0/P1 code audits, live edge probes, security red-team checks, and real-browser outage simulations (including simulated Origin downtime for SAM.gov Explorer).

## Dated Audit & Verification Log

| Date | Scope | Result | Reference |
|---|---|---|---|
| **2026-12-15** | SAM.gov 6-year Origin SQLite archive migration, Rounds 1–4 read-only P0/P1 audits, graceful Origin-down degraded mode (Worker + Explorer UI + browser outage/recovery simulation), and full 8-MCP read-only code + live endpoint sweep | All Round 1–3 SAM.gov P1s fixed, deployed, and verified live (`0 P0 / 0 P1` in Round 4); `0 P0 / 0 P1` confirmed across all 8 other MCPs | [SAM.gov](servers/sam-gov-mcp/testing.md) · [Per-server records](#per-server-testing-records) |
| **2026-12-14** | Cross-server silent-error, speed optimization, and Round 2 P0–P2 audits across all 9 local packages, Cloudflare Workers, shared edge/pacing layers, and data loaders | All confirmed P0–P2 findings fixed with offline regression tests and `tools-contract.json` parity verified | Per-server `testing.md` `## History` sections |
| **2026-10-10** | Full content and ground-truth release audit checking realistic federal contracting questions against live government APIs and published source files | All 9 servers verified against official sources before directory launch | [2026-10-10 Content Audit](docs/releases/2026-10-10-content-audit.md) |

## Per-Server Testing Records

Each server maintains a single testing record covering both its local Python package and its hosted Cloudflare Worker (plus loader/origin suites where applicable).

| Server | Testing Record | Automated Coverage | Last Verified |
|---|---|---|---|
| **SAM.gov** | [servers/sam-gov-mcp/testing.md](servers/sam-gov-mcp/testing.md) | 844 offline Python (+ 374 live-gated), 206 Worker, 114 Origin sync/loader/guard | 2026-12-15 |
| **USAspending** | [servers/usaspending-gov-mcp/testing.md](servers/usaspending-gov-mcp/testing.md) | 2,064 offline Python (+ 415 live/fixture-gated), 6 Worker | 2026-12-15 |
| **eCFR** | [servers/ecfr-mcp/testing.md](servers/ecfr-mcp/testing.md) | 429 offline Python (+ 118 live-gated), 34 Worker, 31 loader | 2026-12-15 |
| **Acquisition.gov** | [servers/acquisition-gov-mcp/testing.md](servers/acquisition-gov-mcp/testing.md) | 374 offline Python (+ 3 live-gated), 29 Worker, 91 loader/sync/push | 2026-12-15 |
| **GSA CALC+** | [servers/gsa-calc-mcp/testing.md](servers/gsa-calc-mcp/testing.md) | 385 offline Python (+ 122 live-gated), 12 Worker | 2026-12-15 |
| **BLS OEWS** | [servers/bls-oews-mcp/testing.md](servers/bls-oews-mcp/testing.md) | 326 offline Python (+ 1 live parity), 37 Worker | 2026-12-15 |
| **GSA Per Diem** | [servers/gsa-perdiem-mcp/testing.md](servers/gsa-perdiem-mcp/testing.md) | 356 offline Python (+ 267 live-gated), 41 Worker | 2026-12-15 |
| **Federal Register** | [servers/federal-register-mcp/testing.md](servers/federal-register-mcp/testing.md) | 228 offline Python (+ 105 live-gated), 7 Worker | 2026-12-15 |
| **Regulations.gov** | [servers/regulations-gov-mcp/testing.md](servers/regulations-gov-mcp/testing.md) | 223 offline Python (+ 119 live-gated), 8 Worker | 2026-12-15 |

Shared infrastructure suites: `deploy/shared/edge.test.ts` (43 tests covering edge caching, protocol-era isolation, rate limits, and logging) and `tests/test_release_guards.py` (release and contract guards).

For threat model and vulnerability reporting, see [SECURITY.md](SECURITY.md).
