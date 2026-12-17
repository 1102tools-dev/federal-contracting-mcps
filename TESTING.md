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
| **2026-12-16** | SAM.gov Wave 2 composite entity & exclusion indexes (`aa3f2d2`): added `entities_state_status_name`, `entities_state_naics`, `entities_purpose_status` (dropping redundant `entities_3`), added 5 covering exclusion indexes (`exclusions_2` with `exclusion_id`, `exclusions_program_name`, `exclusions_class_name`, `exclusions_agency_name`, `exclusions_country_name`, dropping obsolete `exclusions_2_stage_*`/`exclusions_4_stage_*`), synced `scripts/load_sam_public.py` + `entity-schema.sql` (incl. `entities_dba_name` and covering `entities_7`/`entities_8` for fresh builds), and removed redundant `state`-only cardinality probe in `entity-tools.ts` | Built all 8 live indexes on `sam-gov-entities` (~3.55M rows written, staying under 50M monthly allowance) and deployed to `sam.1102tools.com`; 214/214 Worker, 43/43 shared `edge.test.ts`, and 88 Python loader/incremental/cost/parity/name-index tests pass; live 8-call cold parallel big-state+NAICS burst finished **8/8 in 105ms total** (83–94ms each), `purpose_of_registration=Z3` 14.6s → 272ms, `primary_naics=5415`+`VA` 2.7s → 171ms, `exclusions(Vessel)` → 87ms | [SAM.gov](servers/sam-gov-mcp/testing.md) |
| **2026-12-16** | SAM.gov Wave 1 entity, exclusion & name-index audit fixes (`b92fc03`): sparse-filter cardinality probe (`business_type_code`, 2–3 digit `primary_naics`/`any_naics`, `state_code`), single-scan name CTE removing forced nationwide `entities_dba_name` scan on filtered fallbacks, deferred-rowid single-`json_each` SBA sort, 4-anchor multi-trigram `possibleNameMatches` (respecting D1's 5-term compound SELECT cap) + 24-trigram cap, 2-letter `exclusions_3` state index without `country=USA` + `MATERIALIZED counts` + deferred-rowid exclusion sort, and per-kind isolation + budget-skip warnings in `sync_sam_name_index.py` / `sam-public-load.yml` | Deployed to `sam.1102tools.com`; 213/213 Worker, 43/43 shared `edge.test.ts`, and 90 Python SAM public/loader/name-index tests pass; live checks confirm `business_type_code=A3` 13.9s → 315ms, `primary_naics=99` 8.5s → 148ms, `any_naics=99` 429 overload → 194ms, `state_code=ZZ` 3.84s → 163ms, `sba=A9` 1.92s → 976ms, `exclusions(state=WY)` → 80ms, and 5/5 major contractor 1-char typos (`Palantr`, `Carahsoft`, `ManTech`, `Lockheed`, `Booz`) resolved as #1 match in 246–451ms | [SAM.gov](servers/sam-gov-mcp/testing.md) |
| **2026-12-16** | SAM.gov high error-rate investigation & fix (`debe955`): `search_entities` D1 index-scan fix (`+e.registration_status` + deferred-rowid sort + correlated `EXISTS` for `business_type_code` and `any_naics`), brief jittered D1 retry backoff, and `deploy/shared/edge.ts` `BAD_INPUT`/`NOT_FOUND` classification for `get_opportunity` attachment/validation `ToolError`s | Deployed to `sam.1102tools.com`; 212/212 Worker, 43/43 shared `edge.test.ts`, all sibling Worker suites, and 12/12 SAM public parity tests pass; live 8-call parallel cold burst 8/8 in ~2s (`primary_naics`+`state_code` ~24s → ~0.27s; `business_type_code=2X` ~7.8s → ~0.18s) | [SAM.gov](servers/sam-gov-mcp/testing.md) |
| **2026-12-16** | SAM.gov 6-year Silent Edits version-diffing + clean backfill (601,837 edits), Rounds 1–3 adversarial audits & fixes (P0 FTS5 covering-index deferred-rowid join, 5 P1s incl. 50+ federal agency acronyms & USACE `ENDIST`, multi-version `revision_history`, `sub_tier`/`office`, Range-GET `Last-Modified`), Full SAM Explorer 9-item UI/API polish, and all-9-MCP edge/validation polish + PyPI releases (`bls-oews-mcp` `1.1.9`, `federal-register-mcp` `1.0.24`, `usaspending-gov-mcp` `1.0.32`) | All P0, P1, silent-error, and approved P2/P3 fixes deployed across all 9 Workers, Pages, `origin-host`, and PyPI; `0 P0 / 0 P1 / 0 silent errors` confirmed in live API + Playwright desktop/mobile verification | [SAM.gov](servers/sam-gov-mcp/testing.md) · [Per-server records](#per-server-testing-records) |
| **2026-12-15** | SAM.gov 6-year Origin SQLite archive migration, Rounds 1–4 read-only P0/P1 audits, graceful Origin-down degraded mode (Worker + Explorer UI + browser outage/recovery simulation), and full 8-MCP read-only code + live endpoint sweep | All Round 1–3 SAM.gov P1s fixed, deployed, and verified live (`0 P0 / 0 P1` in Round 4); `0 P0 / 0 P1` confirmed across all 8 other MCPs | [SAM.gov](servers/sam-gov-mcp/testing.md) · [Per-server records](#per-server-testing-records) |
| **2026-12-14** | Cross-server silent-error, speed optimization, and Round 2 P0–P2 audits across all 9 local packages, Cloudflare Workers, shared edge/pacing layers, and data loaders | All confirmed P0–P2 findings fixed with offline regression tests and `tools-contract.json` parity verified | Per-server `testing.md` `## History` sections |
| **2026-10-10** | Full content and ground-truth release audit checking realistic federal contracting questions against live government APIs and published source files | All 9 servers verified against official sources before directory launch | [2026-10-10 Content Audit](docs/releases/2026-10-10-content-audit.md) |

## Per-Server Testing Records

Each server maintains a single testing record covering both its local Python package and its hosted Cloudflare Worker (plus loader/origin suites where applicable).

| Server | Testing Record | Automated Coverage | Last Verified |
|---|---|---|---|
| **SAM.gov** | [servers/sam-gov-mcp/testing.md](servers/sam-gov-mcp/testing.md) | 844 offline Python (+ 374 live-gated), 214 Worker, 117 Origin sync/loader/guard | 2026-12-16 |
| **USAspending** | [servers/usaspending-gov-mcp/testing.md](servers/usaspending-gov-mcp/testing.md) | 2,066 offline Python (+ 415 live/fixture-gated), 6 Worker | 2026-12-16 |
| **eCFR** | [servers/ecfr-mcp/testing.md](servers/ecfr-mcp/testing.md) | 429 offline Python (+ 118 live-gated), 35 Worker, 31 loader | 2026-12-16 |
| **Acquisition.gov** | [servers/acquisition-gov-mcp/testing.md](servers/acquisition-gov-mcp/testing.md) | 374 offline Python (+ 3 live-gated), 30 Worker, 91 loader/sync/push | 2026-12-16 |
| **GSA CALC+** | [servers/gsa-calc-mcp/testing.md](servers/gsa-calc-mcp/testing.md) | 385 offline Python (+ 122 live-gated), 10 Worker | 2026-12-16 |
| **BLS OEWS** | [servers/bls-oews-mcp/testing.md](servers/bls-oews-mcp/testing.md) | 327 offline Python (+ 1 live parity), 38 Worker | 2026-12-16 |
| **GSA Per Diem** | [servers/gsa-perdiem-mcp/testing.md](servers/gsa-perdiem-mcp/testing.md) | 356 offline Python (+ 267 live-gated), 42 Worker | 2026-12-16 |
| **Federal Register** | [servers/federal-register-mcp/testing.md](servers/federal-register-mcp/testing.md) | 229 offline Python (+ 105 live-gated), 8 Worker | 2026-12-16 |
| **Regulations.gov** | [servers/regulations-gov-mcp/testing.md](servers/regulations-gov-mcp/testing.md) | 223 offline Python (+ 119 live-gated), 8 Worker | 2026-12-16 |

Shared infrastructure suites: `deploy/shared/edge.test.ts` (43 tests covering edge caching, protocol-era isolation, rate limits, and logging) and `tests/test_release_guards.py` (release and contract guards).

For threat model and vulnerability reporting, see [SECURITY.md](SECURITY.md).
