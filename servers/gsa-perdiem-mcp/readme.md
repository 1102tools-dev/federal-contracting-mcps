# gsa-perdiem-mcp

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](license) [![tools: 7](https://img.shields.io/badge/tools-7-007a59?labelColor=172f2a)](#tools)

<!-- mcp-name: com.1102tools/gsa-perdiem-mcp -->

**Free, open-source MCP server for GSA federal per diem rates.** Look up official CONUS lodging and M&IE travel ceilings to estimate trip costs for proposals and IGCEs. Works offline for bundled rates.

[1102tools.com](https://1102tools.com)

> **No longer supported.** The hosted GSA Per Diem server is no longer supported, and this package is no longer maintained. It still works as a free local install in the Claude or ChatGPT desktop app: see [Installation](#installation). To give the core servers long-term support, 1102tools now focuses on SAM.gov, USAspending and eCFR. Acquisition.gov stays hosted until the Revolutionary FAR Overhaul (RFO) is complete.

## What you can ask

- "What travel costs should I include for a three-day site visit to Denver?"
- "Compare current per diem rates for San Diego and Norfolk."
- "List all non-standard per diem areas in Virginia."
- "Build a travel estimate for 3 trips to Seattle (4 nights each) and 2 trips to Washington, DC (3 nights each)."

## Tools

| Tool | What it does |
|---|---|
| `lookup_city_perdiem` | Get monthly lodging and M&IE rates by city and state (optional `county`) |
| `lookup_zip_perdiem` | Get rates by ZIP code from GSA's published ZIP table (optional `county`) |
| `lookup_state_rates` | List every non-standard area (NSA) rate and the standard rate for a state |
| `get_mie_breakdown` | Return the meal-by-meal breakdown (breakfast, lunch, dinner, incidentals) for an M&IE tier |
| `estimate_travel_cost` | Calculate trip lodging and M&IE totals with first and last travel days at 75% M&IE |
| `compare_locations` | Compare lodging and M&IE rates across multiple cities side by side |
| `get_data_status` | Show bundled fiscal years, GSA source files, and which lookups use the live API |

*Per diem rates are federal reimbursement ceilings for CONUS travel (41 CFR 301-11), not actual hotel prices; lodging taxes are generally excluded and OCONUS rates are set separately by DoD and State. Pair with [gsa-calc-mcp](../gsa-calc-mcp) and [bls-oews-mcp](../bls-oews-mcp) for full IGCE pricing.*

## Installation

Local setup (runs on your computer via [`uv`](https://docs.astral.sh/uv/getting-started/installation/) with nothing passing through 1102tools):

```sh
# Claude Code
claude mcp add gsa-perdiem -- uvx --refresh-package gsa-perdiem-mcp --from gsa-perdiem-mcp gsa-perdiem-mcp

# Codex
codex mcp add gsa-perdiem -- uvx --refresh-package gsa-perdiem-mcp --from gsa-perdiem-mcp gsa-perdiem-mcp
```

**Claude Desktop** (`claude_desktop_config.json`) or **ChatGPT Desktop** (Settings → MCP servers → STDIO):

```json
{
  "mcpServers": {
    "gsa-perdiem": {
      "command": "uvx",
      "args": ["--refresh-package", "gsa-perdiem-mcp", "--from", "gsa-perdiem-mcp", "gsa-perdiem-mcp"]
    }
  }
}
```

Local works offline with no API key for bundled fiscal years (ZIP, state, M&IE, city-plus-county, and most city lookups). For unbundled historical years or unrecognized city names that fall back to the live GSA API, grab a free key at [api.data.gov/signup](https://api.data.gov/signup/) and add `"env": { "PERDIEM_API_KEY": "your-key" }` to the config block. Restart your client and the 7 tools appear.

---

[Prompt Guide (PDF)](https://1102tools.com/downloads/1102tools-prompt-guide.pdf) · [Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [Testing record](testing.md) · [All 9 MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](license)). Independently built and not affiliated with or endorsed by any federal agency.
