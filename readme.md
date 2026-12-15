# The Free GovCon Toolkit · Federal Contracting MCPs

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![Cloudflare Workers](https://img.shields.io/badge/hosted%20on-Cloudflare%20Workers-007a59?logo=cloudflare&logoColor=white&labelColor=172f2a)](https://github.com/1102tools-dev/federal-contracting-mcps/tree/main/deploy)

**Everything you'd normally pay thousands a year for in a GovCon platform, free, open source, and ready right now at [1102tools.com](https://1102tools.com). No login, no paywall, no tracking.**

- **9 free MCP servers** in the Claude and ChatGPT directories (or run locally): SAM.gov, USAspending, GSA CALC+, BLS OEWS, GSA Per Diem, eCFR, Federal Register, Regulations.gov, and Acquisition.gov.
- **[SAM.gov Explorer](https://1102tools.com/sam-explorer):** 6 years of history, plus 90 days of active attachments (PDF, DOCX, XLSX, ZIP with OCR), closed Sources Sought, sole-source J&As, and daily silent edits.
- **[Daily SAM.gov Email Alerts](https://1102tools.com/sam-alerts):** one digest a day for new and updated opportunities matching your filters.
- **[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf):** ready-to-run capture, pricing, teaming, and FAR workflows.
- **[Bulk Federal Data Downloads](https://1102tools.com/bulk-downloads):** direct links to official public agency files — SAM.gov CSVs (FY1998+), eCFR XML (all 50 titles), BLS OEWS wages, and GSA Per Diem spreadsheets.
- **[Bulk eCFR Downloads](https://1102tools.com/ecfr-downloads):** direct no-login links to official GovInfo bulk XML for Title 48 (FAR and agency supplements) and all 50 CFR titles.

<a href="https://1102tools.com/usage"><img src="https://1102tools.com/data/usage-card.svg" alt="Live usage: 30-day hosted MCP tool calls across Claude, ChatGPT, Codex, and more" width="560"></a>

## Why $0 beats paid platforms

| Instead of | You get |
|---|---|
| Paying thousands a year for HigherGov, GovWin, or GovTribe | $0. No login, no paywall, no subscription, MIT-licensed |
| Live-only SAM.gov lookups (all an official connector would cover) | 6 years of history, plus 90 days of active attachments (PDF, DOCX, XLSX, ZIP with OCR), closed Sources Sought, sole-source J&As, daily edit history, and daily email alerts |
| An AI guessing at award amounts, labor rates, and FAR text | Answers pulled straight from official government records, with the source and date |
| Waiting on IT to install software | Hosted versions in the Claude and ChatGPT directories with no key, or run locally |

<a id="available-in-claude-and-chatgpt"></a>

## Local or hosted

**Hosted** runs on Cloudflare Workers with no account or user API key (works on web, desktop, and phone). **Local** runs on your computer via `uvx` with your own full rate limits and nothing passing through 1102tools. [Compare Local vs Hosted](https://1102tools.com/#local-or-hosted) · [Privacy](https://1102tools.com/privacy)

| MCP | Best for | Claude (hosted) | ChatGPT (hosted) | Local |
|---|---|---|---|---|
| [SAM.gov](https://1102tools.com/mcp/sam-gov) | Open opportunities, 6-year archive, 90-day active attachments, J&As, daily edits, entities & exclusions | [Add](https://claude.ai/directory/sam-gov-by-1102tools) (6 tools) | [Add](https://chatgpt.com/plugins/plugin_asdk_app_6ad986ea765081919a8856a5b5233f40) (6 tools) | [Setup](servers/sam-gov-mcp#installation) (20 tools, free key) |
| [USAspending](https://1102tools.com/mcp/usaspending) | Past awards, incumbents, recompetes, and agency spending | [Add](https://claude.ai/directory/usaspending-by-1102tools) | [Add](https://chatgpt.com/plugins/plugin_asdk_app_6a9ee668cc248191a0bdb9911b546799) | [Setup](servers/usaspending-gov-mcp#installation) |
| [eCFR](https://1102tools.com/mcp/ecfr) | Exact FAR, DFARS, and agency supplement clause text & history | [Add](https://claude.ai/directory/ecfr-by-1102tools) | [Add](https://chatgpt.com/plugins/plugin_asdk_app_6a9ef0341b04819192935fd4e5cd9b34) | [Setup](servers/ecfr-mcp#installation) |
| [Acquisition.gov](https://1102tools.com/mcp/acquisition-gov) | FAR Overhaul (RFO) model text and agency class deviations | [Add](https://claude.ai/directory/acquisition-gov-by-1102tools) | [Add](https://chatgpt.com/plugins/plugin_asdk_app_6ab2757102e08191887f75cc506c2333) | [Setup](servers/acquisition-gov-mcp#install) |
| [GSA CALC+](https://1102tools.com/mcp/gsa-calc) | Awarded GSA labor ceiling rates for proposals and IGCEs | [Add](https://claude.ai/directory/gsa-calc-by-1102tools) | [Add](https://chatgpt.com/plugins/plugin_asdk_app_6a9eeeebfa8c81918945df0945276cb1) | [Setup](servers/gsa-calc-mcp#installation) |
| [BLS OEWS](https://1102tools.com/mcp/bls-oews) | Occupational market wage benchmarks by metro area | [Add](https://claude.ai/directory/bls-oews-by-1102tools) | [Add](https://chatgpt.com/plugins/plugin_asdk_app_6ab872bf5360819186af0917c923e57e) | [Setup](servers/bls-oews-mcp#installation) |
| [GSA Per Diem](https://1102tools.com/mcp/gsa-per-diem) | Lodging and M&IE travel rates for proposals and IGCEs | [Add](https://claude.ai/directory/gsa-perdiem-by-1102tools) | [Add](https://chatgpt.com/plugins/plugin_asdk_app_6ab85f56d4ec8191970ab75fdeddd2f9) | [Setup](servers/gsa-perdiem-mcp#installation) |
| [Federal Register](https://1102tools.com/mcp/federal-register) | Proposed FAR rules, final rules, and open comment periods | [Add](https://claude.ai/directory/federal-register-by-1102tools) | [Add](https://chatgpt.com/plugins/plugin_asdk_app_6ad989cff4d4819187ca95781427b399) | [Setup](servers/federal-register-mcp#installation) |
| [Regulations.gov](https://1102tools.com/mcp/regulations-gov) | Public rulemaking dockets and contractor comments | [Add](https://claude.ai/directory/regulations-gov-by-1102tools) | [Add](https://chatgpt.com/plugins/plugin_asdk_app_6ad988bee41c8191a72c0b0e94d84eb9) | [Setup](servers/regulations-gov-mcp#installation) (free key) |

*SAM.gov hosted has 6 keyless tools (6 years of history, plus 90 days of active attachments, daily edits, entities, exclusions). Local adds 14 more tools (live APIs, reps & certs, integrity, contract awards) with a free SAM.gov key. [Compare editions](servers/sam-gov-mcp#two-editions-hosted-or-full).*

### Local setup

Give this page to Claude or ChatGPT and ask it to set up any server for you, or install [`uv`](https://docs.astral.sh/uv/getting-started/installation/) and add the server:

```sh
# local OS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh

# Example (Claude Code / Codex)
claude mcp add usaspending -- uvx --refresh-package usaspending-gov-mcp --from usaspending-gov-mcp usaspending-mcp
codex mcp add usaspending -- uvx --refresh-package usaspending-gov-mcp --from usaspending-gov-mcp usaspending-mcp
```

For Claude Desktop (`claude_desktop_config.json`), ChatGPT Desktop (Settings → MCP servers → STDIO), or Windows (`irm https://astral.sh/uv/install.ps1 | iex`), copy the exact block from each server's setup link above.

## Security, privacy & architecture

For security and engineering teams evaluating 1102tools:

- **MIT-licensed, auditable end to end:** All nine Python packages (`servers/`), Cloudflare Workers (`deploy/`), data loaders (`scripts/`), and release workflows (`.github/workflows/`) are public in this repo.
- **Zero-trust local option:** Every server is published on PyPI (`uvx`) and runs 100% locally with zero traffic touching 1102tools.
- **Zero query or IP logging on hosted:** Operational telemetry in [`deploy/shared/edge.ts`](deploy/shared/edge.ts) logs only `{service, tool, client, status, result, ms, param_names}` — never search terms, parameter values, results, user IDs, or IP addresses.
- **Supply-chain provenance:** PyPI packages publish directly from SHA-pinned GitHub Actions via PyPI Trusted Publishing (OIDC) — no manual uploads; Worker deploys verify `release_sha`, `tools-contract.json` parity, and live lookups before completing.
- **Hardened edge & failover:** Cloudflare Workers with D1 read-replication and R2 storage, Origin with automatic Container failover and circuit breakers, streaming byte-bounded body readers, fail-closed protocol-versioned caching, and Durable Object / D1 upstream budget coordination.

Full threat model and vulnerability reporting: **[SECURITY.md](SECURITY.md)** · **[Privacy](https://1102tools.com/privacy)**

## Testing

Over **6,000 automated offline tests** across the nine Python packages, Cloudflare Workers, shared edge/pacing layers, and data loaders — plus verified tool-schema checks (`tools-contract.json`), live-source parity tests, daily CI runs against the newest MCP SDK, and 30-minute production health checks.

Testing records: [SAM.gov](servers/sam-gov-mcp/testing.md) · [USAspending](servers/usaspending-gov-mcp/testing.md) · [GSA CALC+](servers/gsa-calc-mcp/testing.md) · [BLS OEWS](servers/bls-oews-mcp/testing.md) · [GSA Per Diem](servers/gsa-perdiem-mcp/testing.md) · [eCFR](servers/ecfr-mcp/testing.md) · [Federal Register](servers/federal-register-mcp/testing.md) · [Regulations.gov](servers/regulations-gov-mcp/testing.md) · [Acquisition.gov](servers/acquisition-gov-mcp/testing.md)

## License

MIT licensed. Independently built and not affiliated with or endorsed by any federal agency.
