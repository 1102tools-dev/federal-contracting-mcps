# Regulations.gov MCP

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![tools: 9](https://img.shields.io/badge/tools-9-007a59?labelColor=172f2a)](#tools)

<!-- mcp-name: com.1102tools/regulations-gov-mcp -->

**Search federal rulemaking dockets, proposed rules, comment deadlines, and contractor comments on Regulations.gov — free and open source.**

[Server page](https://1102tools.com/mcp/regulations-gov) · [Watch demo](https://1102tools.com/downloads/1102tools-regulations-gov-demo.mp4?v=20261213i) · [1102tools.com](https://1102tools.com)

**Hosted** requires no API key. **Local** uses a free `REGULATIONS_GOV_API_KEY` from [api.data.gov](https://api.data.gov/signup/).

## Hosted setup (no key, no install)

Hosted runs on Cloudflare Workers, stays updated automatically, and works on web, desktop, and mobile.

- **Claude:** [Add from the Claude directory](https://claude.ai/directory/regulations-gov-by-1102tools)
- **ChatGPT:** [Add from the ChatGPT directory](https://chatgpt.com/plugins/plugin_asdk_app_6ad988bee41c8191a72c0b0e94d84eb9)
- **Google Antigravity / other MCP clients:** Connect to `https://regulations-gov.1102tools.com/mcp` ([Antigravity setup](https://1102tools.com/mcp/regulations-gov#antigravity))

## What you can ask

- "What did other contractors say in their comments on this FAR rule?"
- "Which procurement rulemaking dockets have open comment periods right now, and when do they close?"
- "Search rulemaking dockets related to cybersecurity at DoD."
- "Find SBA rules on small business size standards and pull the public comments."

## Tools

| Tool | What it does |
|---|---|
| `search_documents` | Search proposed rules, final rules, and notices across dockets |
| `get_document_detail` | Get full document details and attachment links |
| `search_comments` | Search public comments by docket, document, or keyword |
| `get_comment_detail` | Read full comment text and submitter details |
| `search_dockets` | Search federal rulemaking and nonrulemaking dockets |
| `get_docket_detail` | Get docket metadata, abstract, and RIN |
| `open_comment_periods` | List open comment periods across procurement agencies |
| `far_case_history` | Trace a FAR or DFARS rulemaking case and its docket documents |
| `get_access_status` | Check whether a local API key is configured without revealing it |

## Installation

Run **Local** on your computer via [`uv`](https://docs.astral.sh/uv/getting-started/installation/) for your own 1,000 requests/hour rate limit with nothing passing through 1102tools. Get a free key in 30 seconds at [api.data.gov/signup](https://api.data.gov/signup/) (the same key works for other api.data.gov services like GSA Per Diem).

**Claude Code / Codex:**
```sh
claude mcp add regulations-gov -e REGULATIONS_GOV_API_KEY=your-key -- uvx --refresh-package regulationsgov-mcp --from regulationsgov-mcp regulationsgov-mcp
codex mcp add regulations-gov --env REGULATIONS_GOV_API_KEY=your-key -- uvx --refresh-package regulationsgov-mcp --from regulationsgov-mcp regulationsgov-mcp
```

**Claude Desktop** (`claude_desktop_config.json`) or **ChatGPT Desktop** (Settings → MCP servers → STDIO):
```json
{
  "mcpServers": {
    "regulationsgov": {
      "command": "uvx",
      "args": ["--refresh-package", "regulationsgov-mcp", "--from", "regulationsgov-mcp", "regulationsgov-mcp"],
      "env": {
        "REGULATIONS_GOV_API_KEY": "paste-your-api-data-gov-key-here"
      }
    }
  }
}
```

You can also give this page to Claude or ChatGPT and ask it to set up the server for you.

---

[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf) · [Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [Testing record](testing.md) · [All 9 MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](license)). Independently built and not affiliated with or endorsed by any federal agency.
