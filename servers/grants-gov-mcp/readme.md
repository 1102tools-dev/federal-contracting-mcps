# Grants.gov MCP

[![price: free](https://img.shields.io/badge/price-free-007a59?labelColor=172f2a)](https://1102tools.com/#why) [![license: MIT](https://img.shields.io/badge/license-MIT-007a59?labelColor=172f2a)](../../license) [![hosted: 5 tools](https://img.shields.io/badge/hosted-5%20tools-007a59?labelColor=172f2a)](#tools)

**Search and read federal grant opportunities posted on Grants.gov from your AI chat: open, forecasted, closed, and archived. Free, open source, and no API key or login required.**

[Server page](https://1102tools.com/mcp/grants-gov) · [For universities](https://1102tools.com/universities) · [1102tools.com](https://1102tools.com)

I built this first for university research and sponsored-programs offices. It works the same way for nonprofits and for state, local, and tribal governments.

**Grants.gov vs. USAspending:** Grants.gov lists the opportunities you can apply for. [USAspending MCP](https://1102tools.com/mcp/usaspending) shows who won past awards. Find an open grant here, then use its assistance listing (CFDA) number in USAspending to see who has won money from that program before.

## Hosted setup (no key, no install)

This server is Hosted only. Install it from the [Claude directory](https://claude.ai/plugins/id/plugin_01Sf91KQCJ2kVrfNyXj7iWZu), or add it by its address:

```text
https://grants-gov.1102tools.com/mcp
```

- **Claude:** Install it from the [Claude directory](https://claude.ai/plugins/id/plugin_01Sf91KQCJ2kVrfNyXj7iWZu). Or open [Connectors](https://claude.ai/customize/connectors), choose **Add**, then **Add custom connector**, and paste the address. On Team and Enterprise plans, an owner adds it first under **Organization settings → Connectors**.
- **ChatGPT:** Open [Plugins](https://chatgpt.com/plugins), select the plus button, then **Add custom MCP server**. Paste the address and choose no authentication. Your workspace's settings may limit who can add one.
- **Google Antigravity / other MCP clients:** Connect to the address above as a remote MCP server (Streamable HTTP).

**Claude Code / Codex:**
```sh
claude mcp add --transport http grants-gov https://grants-gov.1102tools.com/mcp
codex mcp add grants-gov --url https://grants-gov.1102tools.com/mcp
```

**University AI platforms:** If your campus runs its own AI platform and it supports outside MCP servers, an administrator adds the address as a remote MCP server. There are no API keys or user accounts to manage. See [1102tools for universities](https://1102tools.com/universities).

## What you can ask

- "Find open NIH opportunities that public universities can apply for and that close in the next 60 days."
- "What is open or forecasted under CFDA number 93.103?"
- "Which open National Science Foundation opportunities can a private university apply for, including the unrestricted ones?"
- "What has the Department of Energy forecasted that isn't open for applications yet?"
- "Which open education grants don't require cost sharing?"
- "Read opportunity [NUMBER] and list the due date, award ceiling, eligibility, and agency contact."
- "Which open opportunities ask for a letter of intent, and when is each one due?"
- "How many opportunities has this program posted each year, and when did the last one close?"
- With USAspending connected: "Find an open rural health grant, then show which universities have won awards under the same CFDA number."

Tell your AI whether your school is public or private. Grants.gov lists them as separate applicant types, and opportunities open to everyone are usually listed only as unrestricted.

## Tools

| Tool | What it does |
|---|---|
| `search_grants` | Search opportunities by keyword, agency, CFDA number, applicant type, category, status, dates, award ceiling, and cost sharing |
| `get_grant` | Read one opportunity in full: description, dates, who can apply, award amounts, cost sharing, agency contact, its Grants.gov link, and the text of its attachments |
| `search_attachments` | Search inside the attachments of open and forecasted opportunities, such as full announcements and instructions, by keyword, agency, applicant type, dates, and award ceiling, or check one opportunity's attachments for several words at once |
| `summarize_grants` | Count opportunities by agency, applicant type, category, status, posted year, or CFDA number |
| `get_data_status` | Check the date of the Grants.gov file in use, how many opportunities it holds, and its limitations |

## What the data covers

Opportunity records come from Grants.gov's public daily file, and each answer includes the file's date. Attachments are read from Grants.gov on a schedule.

**Included**
- Opportunity records for grants, cooperative agreements, and other assistance: open, forecasted, closed, and archived
- Descriptions, eligibility, CFDA numbers, award amounts as the agency entered them, cost sharing, and the agency's contact text and email (separate contact names and phone numbers for forecasts only)
- Estimated dates for forecasts, which agencies can change
- The text of attachments for open and forecasted opportunities, and of the NIH and NSF announcement pages some of them point to

**Not included**
- Application packages, and attachments of closed and archived opportunities, which are on the opportunity's Grants.gov page
- Announcements on other agency sites. The answer gives the link when the agency lists one
- The end of very long titles and descriptions, which the file cuts off. The full text is on the opportunity's Grants.gov page
- Award results. Use [USAspending MCP](https://1102tools.com/mcp/usaspending) for past awards
- Changes made on Grants.gov after the current file came out

This server can't submit an application. You apply on Grants.gov. Confirm the due date, eligibility, and full announcement there first.

## Limits and privacy

- **Limits:** Hosted capacity is shared. The current limits are at [1102tools.com/limits](https://1102tools.com/limits).
- **Privacy:** Your searches aren't logged or sent to Grants.gov, and I don't keep your IP address. [Read the privacy notice](https://grants-gov.1102tools.com/privacy).
- **No Local version:** If you don't want anything to pass through 1102tools, search the same opportunities at [Grants.gov](https://www.grants.gov/search-grants).

---

[Security](https://1102tools.com/security) · [Privacy](https://1102tools.com/privacy) · [All MCP servers](../../#local-or-hosted)<br>
MIT licensed ([license](../../license)). Independently built and not affiliated with or endorsed by any federal agency. This product uses the Grants.gov API but is not endorsed or certified by the U.S. Department of Health and Human Services.
