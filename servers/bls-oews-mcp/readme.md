# bls-oews-mcp

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![tools: 8](https://img.shields.io/badge/tools-8-007a59?labelColor=172f2a)](#tools)

<!-- mcp-name: com.1102tools/bls-oews-mcp -->

**Free, open-source MCP server for BLS Occupational Employment and Wage Statistics (OEWS).** Look up official market wages by occupation and metro area for price proposals, IGCEs, and labor-market research. No API key required, Hosted or Local.

[Server page](https://1102tools.com/mcp/bls-oews) · [Watch demo](https://1102tools.com/downloads/1102tools-bls-oews-demo.mp4) · [1102tools.com](https://1102tools.com)

## Hosted setup (no API key)

- **Claude:** [Add BLS OEWS by 1102tools](https://claude.ai/directory/bls-oews-by-1102tools)
- **ChatGPT:** [Add BLS OEWS by 1102tools](https://chatgpt.com/plugins/plugin_asdk_app_6ab872bf5360819186af0917c923e57e)
- **Google Antigravity / other MCP clients:** connect to `https://bls-oews.1102tools.com/mcp` ([Antigravity setup](https://1102tools.com/mcp/bls-oews#antigravity))

## What you can ask

- "What do Software Developers (SOC 15-1252) earn in the Washington, DC metro area?"
- "Compare Information Security Analyst wages across Washington DC, Seattle, and Baltimore."
- "Build a fully burdened labor rate from BLS wages for a Program Manager, Software Developer, and Help Desk Specialist in the DC metro area using a 2.0x burden factor."
- "How do Systems Analyst wages in Virginia compare to the national median?"

## Tools

| Tool | What it does |
|---|---|
| `get_wage_data` | Pull hourly and annual wage percentiles for an occupation (national, state, or metro) |
| `compare_metros` | Compare wages for one occupation across multiple metro areas |
| `compare_occupations` | Compare wages across multiple occupations in one location |
| `igce_wage_benchmark` | Build wage benchmarks with burdened hourly rate estimates for proposals and IGCEs |
| `detect_latest_year` | Report the bundled OEWS release year and reference month |
| `list_common_soc_codes` | Look up common federal IT and professional-services SOC codes |
| `list_common_metros` | Look up common metropolitan statistical area (MSA) codes |
| `get_data_status` | Show the bundled BLS release, source files, publication dates, and retrieval date |

*Answers come from the latest annual BLS OEWS release, bundled in the package so Local lookups run offline with no request limits. OEWS figures are base wages (no fringe, overhead, G&A, or profit) — apply a burden factor for proposal pricing and pair with [gsa-calc-mcp](../gsa-calc-mcp) for awarded GSA ceilings. BLS.gov cannot vouch for data or analyses derived after retrieval.*

## Installation

For **Local** setup (runs on your computer via [`uv`](https://docs.astral.sh/uv/getting-started/installation/) with nothing passing through 1102tools):

```sh
# Claude Code
claude mcp add bls-oews -- uvx --refresh-package bls-oews-mcp --from bls-oews-mcp bls-oews-mcp

# Codex
codex mcp add bls-oews -- uvx --refresh-package bls-oews-mcp --from bls-oews-mcp bls-oews-mcp
```

**Claude Desktop** (`claude_desktop_config.json`) or **ChatGPT Desktop** (Settings → MCP servers → STDIO):

```json
{
  "mcpServers": {
    "bls-oews": {
      "command": "uvx",
      "args": ["--refresh-package", "bls-oews-mcp", "--from", "bls-oews-mcp", "bls-oews-mcp"]
    }
  }
}
```

Restart your client and the 8 tools appear. On first run, the bundled database (~50 MB) decompresses into your user cache directory (override with `BLS_OEWS_DATA_DIR`).

---

[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf) · [Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [Testing record](testing.md) · [All 9 MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](license)). Independently built and not affiliated with or endorsed by any federal agency.
