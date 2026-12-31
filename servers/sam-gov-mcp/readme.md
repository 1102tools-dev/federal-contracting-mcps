# SAM.gov MCP (`sam-gov-mcp`)

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![hosted: 7 tools](https://img.shields.io/badge/hosted-7%20tools-007a59?labelColor=172f2a)](#two-editions-hosted-or-full) [![local: 20 tools](https://img.shields.io/badge/local-20%20tools-007a59?labelColor=172f2a)](#two-editions-hosted-or-full)

<!-- mcp-name: com.1102tools/sam-gov-mcp -->

Search active SAM.gov opportunities alongside 6 years of archived notices, 90 days of active solicitation attachments (PDF, DOCX, XLSX, ZIP with OCR), closed Sources Sought, sole-source J&As, daily edit history, entity registrations, and exclusions straight from your AI chat.

[Server page](https://1102tools.com/mcp/sam-gov) · [Watch demo](https://1102tools.com/downloads/1102tools-sam-gov-free-ai.mp4?v=20261213k) · [1102tools.com](https://1102tools.com)<br>
Also free on the web: [SAM.gov Explorer](https://1102tools.com/sam-explorer) · [Daily Email Alerts](https://1102tools.com/sam-alerts) · [Bulk SAM.gov Downloads](https://1102tools.com/sam-downloads)

## Hosted setup (no API key)

- **Claude:** [Install from the Claude directory](https://claude.ai/directory/sam-gov-by-1102tools)
- **ChatGPT:** [Install from the ChatGPT directory](https://chatgpt.com/plugins/plugin_asdk_app_6ad986ea765081919a8856a5b5233f40)
- **Google Antigravity / other MCP clients:** Connect to `https://sam.1102tools.com/mcp` ([Antigravity setup](https://1102tools.com/mcp/sam-gov#antigravity))

## Two editions: hosted or full

| | Hosted (7 tools) | Local full edition (20 tools) |
|---|---|---|
| API key | None | Free SAM.gov key (`SAM_API_KEY`, expires every 90 days) |
| Opportunities | 6 years of history, plus 90 days of active attachments (extracted text from public PDF, DOCX, XLSX, and ZIP files, including OCR on scanned PDFs), J&As, award notices, daily edit history | Live SAM.gov Opportunities API (active notices only; no 6-year archive or attachment text) |
| Entities & exclusions | Public entity registrations, SBA/business codes, and exclusions from SAM.gov public files | Live Entity Management, Exclusions, reps & certs, FAPIIS integrity records |
| Extra data | — | Contract awards (FPDS), FFATA subawards, Federal Hierarchy, PSC lookup |
| Best for | Daily capture, archive research, quick vetting on web, desktop, or phone | Full FAR 9.104-1 checks, reps & certs, contract award mods, and your own API limits |

Hosted answers include source file names and dates. Extracted attachment text covers public active SAM.gov PDF, DOCX, XLSX, and ZIP files in a rolling 90-day window (including Tesseract OCR on scanned PDFs); external-portal notices (such as Navy PIEE/NECO or DLA DIBBS), Login.gov/CUI-restricted attachments, and opted-out entities are not in the hosted edition. Always confirm official solicitation documents, current registration, SBA certification status, and deadlines on SAM.gov.

## What you can ask

- "Find open small business set-aside solicitations for NAICS 541512 closing in the next 30 days."
- "Search archived sole-source justifications and award notices mentioning ServiceNow over the past 6 years."
- "Pull solicitation [NOTICE ID] with its extracted attachment text, archived earlier notices, and any deadline or set-aside changes."
- "Run a vendor check on [COMPANY or UEI]: registration status, socioeconomic codes, and any active exclusions."
- "Search the attachments of active IT services solicitations for 'transition plan' and show the file and page of each match."

## Tools

### Hosted (7 tools, no key)

- **Opportunities:** `search_opportunities`, `get_opportunity`, `summarize_opportunities`
- **Attachments:** `search_attachments`
- **Entities & exclusions:** `search_entities`, `search_exclusions`
- **Freshness:** `get_data_status`

### Local full edition (20 tools, free key)

- **Entities (5):** `lookup_entity_by_uei`, `lookup_entity_by_cage`, `search_entities`, `get_entity_reps_and_certs`, `get_entity_integrity_info`
- **Exclusions & vetting (3):** `check_exclusion_by_uei`, `search_exclusions`, `vendor_responsibility_check`
- **Opportunities (2):** `search_opportunities`, `get_opportunity_description`
- **Contract awards (3):** `search_contract_awards`, `lookup_award_by_piid`, `search_deleted_awards`
- **Subawards (2):** `search_acquisition_subawards`, `search_assistance_subawards`
- **Federal Hierarchy & PSC (4):** `search_federal_organizations`, `get_organization_hierarchy`, `lookup_psc_code`, `search_psc_free_text`
- **Key check (1):** `get_access_status`

## Installation

Local setup runs the full 20-tool edition on your computer via [`uv`](https://docs.astral.sh/uv/getting-started/installation/). Get a free API key at [SAM.gov Help](https://sam.gov/help) (non-federal accounts with a SAM role and federal personal accounts get 1,000 calls/day; keys expire every 90 days).

**Claude Code**

```sh
claude mcp add -e SAM_API_KEY=your-key sam-gov -- uvx --refresh-package sam-gov-mcp --from sam-gov-mcp sam-gov-mcp
```

**Codex**

```sh
codex mcp add --env SAM_API_KEY=your-key sam-gov -- uvx --refresh-package sam-gov-mcp --from sam-gov-mcp sam-gov-mcp
```

**Claude Desktop (`claude_desktop_config.json`)**

```json
{
  "mcpServers": {
    "sam-gov": {
      "command": "uvx",
      "args": ["--refresh-package", "sam-gov-mcp", "--from", "sam-gov-mcp", "sam-gov-mcp"],
      "env": {
        "SAM_API_KEY": "SAM-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
      }
    }
  }
}
```

**ChatGPT Desktop:** Open Settings → MCP servers → Add STDIO server with command `uvx`, args `--refresh-package sam-gov-mcp --from sam-gov-mcp sam-gov-mcp`, and environment variable `SAM_API_KEY`.

---

[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf) · [Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [Testing record](testing.md) · [All MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](license)). Independently built and not affiliated with or endorsed by any federal agency.
