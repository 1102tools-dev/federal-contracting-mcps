# eCFR MCP (`ecfr-mcp`)

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![tools: 13](https://img.shields.io/badge/tools-13-007a59?labelColor=172f2a)](#tools)

<!-- mcp-name: com.1102tools/ecfr-mcp -->

Look up exact FAR, DFARS, agency FAR supplement, and Title 1–50 CFR text, definitions, and version history straight from eCFR with no API key.

[Server page](https://1102tools.com/mcp/ecfr) · [Watch demo](https://1102tools.com/downloads/1102tools-ecfr-demo.mp4?v=20261213i) · [Bulk eCFR Downloads](https://1102tools.com/ecfr-downloads) · [1102tools.com](https://1102tools.com)

> **Working under the FAR Overhaul (RFO)?** Codified FAR and agency supplement text lives here in eCFR; RFO model text and agency class deviations live in the [Acquisition.gov MCP](https://1102tools.com/mcp/acquisition-gov).

## Hosted setup (no API key)

- **Claude:** [Install from the Claude directory](https://claude.ai/directory/ecfr-by-1102tools)
- **ChatGPT:** [Install from the ChatGPT directory](https://chatgpt.com/plugins/plugin_asdk_app_6a9ef0341b04819192935fd4e5cd9b34)
- **Google Antigravity / other MCP clients:** Connect to `https://ecfr.1102tools.com/mcp` ([Antigravity setup](https://1102tools.com/mcp/ecfr#antigravity))

## What you can ask

- "Show the current text of FAR 52.212-4 and summarize what it requires."
- "What does FAR Part 19 say about small business set-asides?"
- "Look up the FAR 2.101 definition of 'commercial product'."
- "Compare DFARS 252.227-7014 across its last two amendments and show what changed."

## Tools

13 tools covering the eCFR API (no key required, hosted or local):

- **FAR & clause workflows (5):** `lookup_far_clause`, `find_far_definition`, `list_sections_in_part`, `compare_versions`, `find_recent_changes`
- **Core CFR lookup & search (8):** `get_cfr_content`, `get_cfr_structure`, `search_cfr`, `get_version_history`, `get_ancestry`, `list_agencies`, `get_corrections`, `get_latest_date`

### Hosted answers

The hosted server answers current regulation text, structure, ancestry, definitions, agencies and latest dates from a copy of the eCFR kept up to date hourly, and reads ecfr.gov live for anything the copy can't answer exactly (past dates, raw XML). `find_recent_changes` and `get_corrections` answer from eCFR's version lists (the last 365 days) and corrections, saved at least daily; an older question, a list over 26 hours old or a version issued since the list was saved goes to ecfr.gov live. `search_cfr`, `get_version_history` and `compare_versions` always read ecfr.gov live: eCFR's search ranks, scores and excerpts results its own way, which a search of the copy can't reproduce.

## Installation

Run locally on your computer via [`uv`](https://docs.astral.sh/uv/getting-started/installation/) with no API key.

**Claude Code**

```sh
claude mcp add ecfr -- uvx --refresh-package ecfr-mcp --from ecfr-mcp ecfr-mcp
```

**Codex**

```sh
codex mcp add ecfr -- uvx --refresh-package ecfr-mcp --from ecfr-mcp ecfr-mcp
```

**Claude Desktop (`claude_desktop_config.json`)**

```json
{
  "mcpServers": {
    "ecfr": {
      "command": "uvx",
      "args": ["--refresh-package", "ecfr-mcp", "--from", "ecfr-mcp", "ecfr-mcp"]
    }
  }
}
```

**ChatGPT Desktop:** Open Settings → MCP servers → Add STDIO server with command `uvx` and args `--refresh-package ecfr-mcp --from ecfr-mcp ecfr-mcp`.

---

[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf) · [Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [Testing record](testing.md) · [All 9 MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](license)). Independently built and not affiliated with or endorsed by any federal agency.
