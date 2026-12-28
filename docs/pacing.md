# MCP request pacing

This file covers how the local packages pace their own requests. Hosted limits are at [1102tools.com/limits](https://1102tools.com/limits).

Defaults for release `v1.0.26`, September 13, 2026.

## Default request pacing

These numbers describe the MCP's configured safeguards. They are not agency-published quotas or guaranteed response times. An upstream request is a request from the MCP to its government data source. One tool call may require multiple upstream requests.

| MCP and package version | Minimum time between upstream request starts | Maximum upstream requests in flight | Rolling upstream attempt budget |
| --- | --- | --- | --- |
| USAspending 1.0.9 | 0.6 seconds | 4 | 500 per 300 seconds (5 minutes) |
| GSA CALC+ 1.0.9 | 0.6 seconds | 2 | 500 per 3,600 seconds (1 hour) |
| eCFR 1.0.10, JSON requests | 0.6 seconds | 2 across JSON and XML combined | 500 per 300 seconds (5 minutes), across JSON and XML combined |
| Federal Register 1.0.9 | 0.6 seconds | 2 | 500 per 300 seconds (5 minutes) |

A 0.6-second minimum start interval permits approximately 1.67 request starts per second, or 100 per minute, while budget and concurrency slots remain available. It does not mean two or four requests start every 0.6 seconds. The concurrency number is how many requests may still be awaiting responses at once.

A rolling window counts attempts during the immediately preceding 300 or 3,600 seconds; it does not reset at a fixed clock boundary. Failed and cancelled upstream attempts remain counted. Slow upstream responses and provider cooldowns can reduce the achieved rate.

CALC+ can serve a short batch at the 0.6-second pace, but it cannot sustain 500 requests every five minutes. Its default hourly budget is 500. If those attempts are consumed in approximately five minutes, the earliest attempts begin leaving the hourly window approximately 55 minutes later.

### eCFR XML requests and repeated text retrieval

- **Uncached XML:** one XML fetch at a time, with a minimum three-second wait after the previous XML fetch completes. XML misses also use the shared 500-attempt/five-minute budget and one of the two upstream concurrency slots.
- **Cached XML:** an eligible response is retained for up to 300 seconds (five minutes). A cache hit makes zero additional XML downloads and skips the XML pacing wait. A tool may still need JSON requests, for example to resolve the latest date.
- **Cache bounds:** 128 entries, 32 MiB total, and 2 MiB per entry. Entries may be evicted before five minutes when capacity is needed. Larger XML responses are not cached.
- **Cache identity:** the date, URL path and filters identify a cached response. Repeated requests for different dates or sections are separate entries. Concurrent duplicate misses reuse one download.
- **Freshness:** errors are not cached. An upstream correction to cached content can take up to five minutes to appear, or sooner after eviction/restart.

## Who shares a budget

- Processes on one computer that use the same pacing directory and pacing identity share one budget and one set of concurrency slots. Independent installations do not share that counter.
- Local users may share an outbound address through an office, home router or VPN. Separate local pacing files do not create separate agency allowances: the government API may still limit traffic that shares an address or credential.
- Pacing history persists in its configured directory; deleting that directory removes its history. Update local processes together rather than mixing old and new pacing implementations against one directory.
- When a provider throttles, its `Retry-After` extends the relevant shared cooldown. The MCP does not automatically retry the failed upstream call.

## Other servers: current default pacing

These servers were not accelerated in the September 13 changes. Their pacers serialize requests and wait after completion; the next start is therefore separated by the previous request's duration plus the listed delay.

| MCP | Default wait after a request completes | Maximum requests in flight per pacing identity | Rolling attempt counter in this pacer |
| --- | --- | --- | --- |
| SAM.gov | 3 seconds | 1 | None; provider/key quotas still apply |
| GSA Per Diem | 4 seconds | 1 | None; provider/key quotas still apply |
| Regulations.gov | 4 seconds | 1 | None; provider/key quotas still apply |
| Acquisition.gov | 3 seconds | 1 | None; source-site limits still apply |

BLS OEWS has no pacer since 1.1.0: every tool answers from the bundled OEWS release and makes no upstream request.

Pacing identities incorporate the API bucket and credential where applicable. GSA Per Diem and Regulations.gov both use the `api.data.gov` bucket: using the same credential and pacing directory makes them share the same gate. Different computers can still share provider-side limits when they use the same key.

## Configuration and evidence

The tables describe defaults. `FEDERAL_API_MIN_INTERVAL_SECONDS` can override pacing. In the four accelerated packages, positive values below 0.6 are clamped to 0.6; eCFR XML retains a three-second minimum for positive values. Explicit zero disables pacing for externally managed/offline use. `FEDERAL_API_PACING_DIR` determines the local coordination directory.

The other four pacers use the configured positive interval directly, with the defaults shown above. Changing this setting does not increase the government's quota.

See [USAspending throughput evidence](usaspending-throughput.md), [CALC+, eCFR and Federal Register evidence](keyless-throughput.md), individual server testing records, and each service's `_throughput.py` or `_pacing.py` for implementation and test evidence.
