# gsa-calc-mcp

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![tools: 8](https://img.shields.io/badge/tools-8-007a59?labelColor=172f2a)](#tools)

<!-- mcp-name: com.1102tools/gsa-calc-mcp -->

**Free, open-source MCP server for GSA CALC+ awarded labor ceiling rates.** Check competitor GSA MAS hourly rates, build IGCEs, and test price reasonableness from official GSA records. No API key required, Hosted or Local.

[Server page](https://1102tools.com/mcp/gsa-calc) · [Watch demo](https://1102tools.com/downloads/1102tools-gsa-calc-demo.mp4) · [1102tools.com](https://1102tools.com)

## Hosted setup (no API key)

- **Claude:** [Add GSA CALC+ by 1102tools](https://claude.ai/directory/gsa-calc-by-1102tools)
- **ChatGPT:** [Add GSA CALC+ by 1102tools](https://chatgpt.com/plugins/plugin_asdk_app_6a9eeeebfa8c81918945df0945276cb1)
- **Google Antigravity / other MCP clients:** connect to `https://gsa-calc.1102tools.com/mcp` ([Antigravity setup](https://1102tools.com/mcp/gsa-calc#antigravity))

## What you can ask

- "What GSA ceiling rates have competitors been awarded for a Senior Software Developer with a bachelor's degree and 10+ years of experience?"
- "Is $195/hr competitive for a Cybersecurity Analyst? Check against GSA CALC+ rates."
- "Pull the full GSA MAS labor rate card for Booz Allen Hamilton."
- "Build IGCE labor-rate benchmarks for Program Manager, Systems Engineer, Software Developer, and Help Desk Specialist."

## Tools

| Tool | What it does |
|---|---|
| `keyword_search` | Search across labor categories, vendor names, and contract numbers |
| `exact_search` | Filter by exact field values (pair with `suggest_contains` for title-only rates) |
| `suggest_contains` | Discover exact labor category titles, vendor names, and SIN values |
| `filtered_browse` | Browse rates using filters only (SIN, education, experience, business size, rate range) |
| `igce_benchmark` | Return min, max, average, median, and percentile ceiling rates for a category |
| `price_reasonableness_check` | Compare a proposed hourly rate against the awarded GSA CALC+ distribution |
| `vendor_rate_card` | Pull all awarded labor categories and ceiling rates for a vendor |
| `sin_analysis` | Summarize the rate distribution across a GSA Special Item Number (SIN) |

*CALC+ rates are fully burdened, worldwide GSA MAS ceiling rates — the maximum a contractor can charge, not actual task order prices paid (FAR 8.405-2(d)). Pair with [bls-oews-mcp](../bls-oews-mcp) to compare awarded ceilings against market wages.*

## Installation

For **Local** setup (runs on your computer via [`uv`](https://docs.astral.sh/uv/getting-started/installation/) with your own rate limits and nothing passing through 1102tools):

```sh
# Claude Code
claude mcp add gsa-calc -- uvx --refresh-package gsa-calc-mcp --from gsa-calc-mcp gsa-calc-mcp

# Codex
codex mcp add gsa-calc -- uvx --refresh-package gsa-calc-mcp --from gsa-calc-mcp gsa-calc-mcp
```

**Claude Desktop** (`claude_desktop_config.json`) or **ChatGPT Desktop** (Settings → MCP servers → STDIO):

```json
{
  "mcpServers": {
    "gsa-calc": {
      "command": "uvx",
      "args": ["--refresh-package", "gsa-calc-mcp", "--from", "gsa-calc-mcp", "gsa-calc-mcp"]
    }
  }
}
```

Restart your client and the 8 tools appear.

---

[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf) · [Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [Testing record](testing.md) · [All 9 MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](license)). Independently built and not affiliated with or endorsed by any federal agency.
