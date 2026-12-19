# Federal Register MCP

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![tools: 8](https://img.shields.io/badge/tools-8-007a59?labelColor=172f2a)](#tools)

<!-- mcp-name: com.1102tools/federal-register-mcp -->

**Search proposed FAR rules, final rules, executive orders, public inspection filings, and open comment periods from the Federal Register — free, open source, and no API key required.**

[1102tools.com](https://1102tools.com)

Federal Register tracks what is changing. Pair it with [eCFR MCP](https://1102tools.com/mcp/ecfr) for current codified text and [Regulations.gov MCP](../regulations-gov-mcp) for public comments.

> **No longer supported.** The hosted Federal Register server is no longer supported, and this package is no longer maintained. It still works as a free local install in the Claude or ChatGPT desktop app: see [Installation](#installation). To give the core servers long-term support, 1102tools now focuses on SAM.gov, USAspending and eCFR. Acquisition.gov stays hosted until the Revolutionary FAR Overhaul (RFO) is complete.

## What you can ask

- "Which proposed FAR rules could affect small contractors, and when do comments close?"
- "Trace the full rulemaking history of a FAR case from proposed rule to final rule."
- "Find proposed rules from DoD or SBA published in the last 6 months."
- "Are there any pre-publication procurement documents on public inspection today?"

## Tools

| Tool | What it does |
|---|---|
| `search_documents` | Search rules, notices, and executive orders by agency, keyword, docket, date, or CFR part |
| `get_document` | Get full details for a single Federal Register document by document number |
| `get_documents_batch` | Fetch up to 20 documents in one call |
| `get_facet_counts` | Count documents by type, agency, topic, or time period |
| `get_public_inspection` | Check pre-publication documents scheduled for upcoming Federal Register issues |
| `list_agencies` | List federal agencies and their Federal Register slugs |
| `open_comment_periods` | List open public comment periods sorted by deadline |
| `far_case_history` | Trace a FAR or DFARS rulemaking case from proposed rule to final rule |

## Installation

Run **Local** on your computer via [`uv`](https://docs.astral.sh/uv/getting-started/installation/) for your own rate limits with nothing passing through 1102tools. No API key required.

**Claude Code / Codex:**
```sh
claude mcp add federal-register -- uvx --refresh-package federal-register-mcp --from federal-register-mcp federal-register-mcp
codex mcp add federal-register -- uvx --refresh-package federal-register-mcp --from federal-register-mcp federal-register-mcp
```

**Claude Desktop** (`claude_desktop_config.json`) or **ChatGPT Desktop** (Settings → MCP servers → STDIO):
```json
{
  "mcpServers": {
    "federal-register": {
      "command": "uvx",
      "args": ["--refresh-package", "federal-register-mcp", "--from", "federal-register-mcp", "federal-register-mcp"]
    }
  }
}
```

You can also give this page to Claude or ChatGPT and ask it to set up the server for you.

---

[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf) · [Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [Testing record](testing.md) · [All 9 MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](license)). Independently built and not affiliated with or endorsed by any federal agency.
