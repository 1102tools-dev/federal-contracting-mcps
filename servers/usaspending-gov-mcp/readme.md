# USAspending MCP (`usaspending-gov-mcp`)

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![tools: 55](https://img.shields.io/badge/tools-55-007a59?labelColor=172f2a)](#tools)

<!-- mcp-name: com.1102tools/usaspending-gov-mcp -->

Research past federal contracts, incumbents, expiring recompetes, competitor award history, subawards, and agency spending from USAspending.gov with no API key.

[Server page](https://1102tools.com/mcp/usaspending) · [Watch demo](https://1102tools.com/downloads/1102tools-usaspending-demo.mp4?v=20261213i) · [1102tools.com](https://1102tools.com)

## Hosted setup (no API key)

- **Claude:** [Install from the Claude directory](https://claude.ai/directory/usaspending-by-1102tools)
- **ChatGPT:** [Install from the ChatGPT directory](https://chatgpt.com/plugins/plugin_asdk_app_6a9ee668cc248191a0bdb9911b546799)
- **Google Antigravity / other MCP clients:** Connect to `https://usaspending.1102tools.com/mcp` ([Antigravity setup](https://1102tools.com/mcp/usaspending#antigravity))

## What you can ask

- "Who holds the incumbent contract for [REQUIREMENT or AGENCY], how much is it worth, and when does it expire?"
- "Which companies win the most Army IT services contracts under NAICS 541512, and what are their totals by fiscal year?"
- "Pull the full modification history and subawards for contract [PIID]."
- "Find HUBZone set-aside contracts awarded by DoD over the past 3 fiscal years, grouped by agency."

> **DoD 90-day reporting lag:** Department of Defense and USACE contract awards post to USAspending 90 days after signing. For recent DoD awards, check [DoD daily contract announcements](https://www.war.gov/News/Contracts/) (awards over $9M) or award notices in the [SAM.gov MCP](../sam-gov-mcp).

## Tools

55 tools covering the USAspending.gov REST API (no key required) in the local version. The hosted server (`https://usaspending.1102tools.com/mcp`, the Claude and ChatGPT directory apps) offers the 24 most-used tools: `search_awards`, `get_award_count`, `spending_over_time`, `spending_by_category`, `spending_by_transaction`, `lookup_piid`, `get_award_detail`, `get_transactions`, `get_award_funding`, `get_award_subaward_count`, `get_idv_children`, `get_idv_amounts`, `get_idv_activity`, `search_subawards`, `search_recipients`, `get_recipient_profile`, `get_recipient_children`, `autocomplete_recipient`, `list_toptier_agencies`, `autocomplete_psc`, `autocomplete_naics`, `autocomplete_awarding_agency`, `autocomplete_cfda` and `awards_last_updated`. For the full set below, [install it locally](#installation).

| Category | Tools |
|---|---|
| **Award search & spending (8)** | `search_awards`, `get_award_count`, `spending_over_time`, `spending_by_category`, `spending_by_transaction`, `spending_by_geography`, `new_awards_over_time`, `lookup_piid` |
| **Award detail & IDVs (12)** | `get_award_detail`, `get_transactions`, `get_award_funding`, `get_award_funding_rollup`, `get_award_subaward_count`, `get_award_federal_account_count`, `get_award_transaction_count`, `get_idv_children`, `get_idv_amounts`, `get_idv_funding`, `get_idv_funding_rollup`, `get_idv_activity` |
| **Subawards (2)** | `search_subawards`, `spending_by_subaward_grouped` |
| **Recipients (4)** | `search_recipients`, `get_recipient_profile`, `get_recipient_children`, `autocomplete_recipient` |
| **Agencies (9)** | `list_toptier_agencies`, `get_agency_overview`, `get_agency_awards`, `get_agency_budgetary_resources`, `get_agency_sub_agencies`, `get_agency_federal_accounts`, `get_agency_object_classes`, `get_agency_program_activities`, `get_agency_obligations_by_award_category` |
| **Federal accounts (5)** | `list_federal_accounts`, `get_federal_account_detail`, `get_federal_account_object_classes`, `get_federal_account_program_activities`, `get_federal_account_fy_snapshot` |
| **Autocomplete (6)** | `autocomplete_psc`, `autocomplete_naics`, `autocomplete_awarding_agency`, `autocomplete_funding_agency`, `autocomplete_cfda`, `autocomplete_glossary` |
| **Reference & freshness (9)** | `get_naics_details`, `get_psc_filter_tree`, `get_state_profile`, `list_states`, `get_award_types_reference`, `get_def_codes_reference`, `get_glossary`, `get_submission_periods`, `awards_last_updated` |

*Set `USASPENDING_TOOL_PROFILE=acquisition-agent` for a 20-tool core subset; default is `full` (all 55).*

## Installation

Run locally on your computer via [`uv`](https://docs.astral.sh/uv/getting-started/installation/) with no API key. Always include `--from usaspending-gov-mcp usaspending-mcp` (a bare `uvx usaspending-mcp` points to an unrelated PyPI package).

**Claude Code**

```sh
claude mcp add usaspending -- uvx --refresh-package usaspending-gov-mcp --from usaspending-gov-mcp usaspending-mcp
```

**Codex**

```sh
codex mcp add usaspending -- uvx --refresh-package usaspending-gov-mcp --from usaspending-gov-mcp usaspending-mcp
```

**Claude Desktop (`claude_desktop_config.json`)**

```json
{
  "mcpServers": {
    "usaspending": {
      "command": "uvx",
      "args": ["--refresh-package", "usaspending-gov-mcp", "--from", "usaspending-gov-mcp", "usaspending-mcp"]
    }
  }
}
```

**ChatGPT Desktop:** Open Settings → MCP servers → Add STDIO server with command `uvx` and args `--refresh-package usaspending-gov-mcp --from usaspending-gov-mcp usaspending-mcp`.

---

[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf) · [Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [Testing record](testing.md) · [All MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](license)). Independently built and not affiliated with or endorsed by any federal agency.
