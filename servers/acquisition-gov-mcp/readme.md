# Acquisition.gov MCP

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![tools: 5](https://img.shields.io/badge/tools-5-007a59?labelColor=172f2a)](#tools)

<!-- mcp-name: com.1102tools/acquisition-gov-mcp -->

**Read FAR Overhaul (RFO) model text, posted agency class deviations, and official guidance straight from Acquisition.gov — free, open source, and no API key required.**

[Server page](https://1102tools.com/mcp/acquisition-gov) · [Watch demo](https://1102tools.com/downloads/1102tools-acquisition-gov-demo.mp4?v=20261213i) · [1102tools.com](https://1102tools.com)

**RFO vs. codified FAR:** Acquisition.gov publishes FAR Overhaul (RFO) model text and the class deviations agencies issue to adopt it. Model text does not govern a solicitation until an agency issues a deviation. For the codified FAR, DFARS, and agency supplements in Title 48, use [eCFR MCP](https://1102tools.com/mcp/ecfr).

## Hosted setup (no key, no install)

Hosted runs on Cloudflare Workers, stays updated automatically, and works on web, desktop, and mobile. If the 1102tools server is down, lists and lookups answer from a saved list of titles and links (the answer says so and gives its date), and only page text is read live from acquisition.gov.

- **Claude:** [Add from the Claude directory](https://claude.ai/directory/acquisition-gov-by-1102tools)
- **ChatGPT:** [Add from the ChatGPT directory](https://chatgpt.com/plugins/plugin_asdk_app_6ab2757102e08191887f75cc506c2333)
- **Google Antigravity / other MCP clients:** Connect to `https://acquisition-gov.1102tools.com/mcp` ([Antigravity setup](https://1102tools.com/mcp/acquisition-gov#antigravity))

## What you can ask

- "How does the FAR Overhaul change the Part 19 small business rules?"
- "Has GSA or DoD issued a class deviation for Part 12 that affects my proposal?"
- "List all FAR Overhaul model parts and how many agency deviations are posted for each."
- "Pull the official FAR Council deviation guidance and summarize what contracting officers must follow."

## Tools

| Tool | What it does |
|---|---|
| `list_rfo_parts` | List FAR Overhaul model parts with source dates and posted-deviation counts |
| `get_rfo_part` | Read paginated RFO model text for a specific FAR part or section |
| `list_rfo_agency_deviations` | Find posted agency class deviations by agency or FAR part |
| `get_rfo_agency_deviation` | Read page-numbered text and applicability details from a posted deviation PDF |
| `get_rfo_guidance` | Read the RFO FAQ, policy page, or FAR Council deviation guidance |

## Install

Run **Local** on your computer via [`uv`](https://docs.astral.sh/uv/getting-started/installation/) for your own rate limits with nothing passing through 1102tools. No API key required.

**Claude Code / Codex:**
```sh
claude mcp add acquisition-gov -- uvx --refresh-package acquisition-gov-mcp --from acquisition-gov-mcp acquisition-gov-mcp
codex mcp add acquisition-gov -- uvx --refresh-package acquisition-gov-mcp --from acquisition-gov-mcp acquisition-gov-mcp
```

**Claude Desktop** (`claude_desktop_config.json`) or **ChatGPT Desktop** (Settings → MCP servers → STDIO):
```json
{
  "mcpServers": {
    "acquisition-gov": {
      "command": "uvx",
      "args": ["--refresh-package", "acquisition-gov-mcp", "--from", "acquisition-gov-mcp", "acquisition-gov-mcp"]
    }
  }
}
```

You can also give this page to Claude or ChatGPT and ask it to set up the server for you.

---

[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf) · [Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [Testing record](testing.md) · [All 9 MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](license)). Independently built and not affiliated with or endorsed by any federal agency.
