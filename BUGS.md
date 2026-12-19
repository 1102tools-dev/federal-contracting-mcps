# Bugs

Known bugs not fixed yet. Delete a line when it's fixed.

## SAM.gov

- P2: Revision-history times are labeled UTC but are Eastern (5 hours off); `posted_at` shows Eastern time with no zone.
- P2: Some deadlines (e.g. DARPA) come through with no time zone; SAM.gov shows them as Eastern. The source data omits it.
- P2: An award isn't linked to its solicitation when the two use different solicitation numbers (e.g. FA502526PB008 / FA502526QRB02).
- P2: Attachment text is mostly missing for notices posted Sep 20 – Nov 15, 2026 (the one-time backfill only saw notices still active). Clears itself as the 90-day window rolls past, about mid-February 2027; until then "90 days" overstates coverage.
- P3: Searching a solicitation number without dashes (N0024427Q0019) doesn't find the dashed form (N00244-27-Q-0019).
- P3: Awardee text can include a literal "null" and drop the city (e.g. "Daeruk Construction Co., Ltd. null 51584 KOR").
- P3: Award details give the awardee as a name/address string, not its UEI.
- P3: 12 version groups have two rows marked latest (one active, one archived seconds apart).
- P3: Attachments job can end a run early on an empty or short page and still report success; partial text bundles older than 7 days stay unflagged.
- P3: Dead `[PROGRESS]` block after a `break` in the attachments job.
- P3: A failed active load can leave part of the new file labeled with the old file date until the next run.
- P3: `get_data_status` says nothing about attachment freshness.
- P3: .doc, .xls and .pptx attachments are never extracted.

## Acquisition.gov

- P2: A page that still parses but captures less after a layout change goes live with no warning; the index guard allows up to a 40% drop in deviation PDFs.
- P2: A re-uploaded PDF can take about 14 days to reach the server (the daily run rechecks 100 of ~1,440 PDFs).
- P2: A power loss during the ~10-minute daily sync leaves the copy unreadable until the next day's run.
- P2: Signing dates in digital signature stamps are dropped, so `issuance_date` is often null (DoD and DHS Part 42).
- P2: Effective dates are wrong or missing in some deviations (DHS Part 42 null; GSA Part 42 Supplement 1 takes the date of the attached older memo). Dates are only read from the pages requested.
- P2: SEC Part 42 deviation is missing because acquisition.gov links it through a staging host.
- P2: USDA's Part 42 link on acquisition.gov points at the Part 12 memo; the MCP serves it as Part 42 with no warning.
- P2: `updated_since` returns parts with no update date at all (42 returned, 3 actually updated).
- P2: A parent section number ("15.408", "9.104") returns "matches multiple headings" instead of the section.
- P2: Not carried: FSS ordering procedures page, FAR Council guidance for EO 14398 and EO 14402, M-25-26, the 47 practitioner albums, FAR Companion, category management buying guide, full RFO PDF, "You Said We Did".
- P3: Tables are flattened one cell per line; inline links lose their URLs; site menu text is appended to part and guidance pages.
- P3: `applicability_text` picks up unrelated text (DoD, GSA).
- P3: The default deviation call returns pages 1–10 but says `text_truncated: false`.
- P3: Agency names are inconsistent ("Department of Energy (DOE)" vs "Department of Energy DOE", "GSA" vs the full name).
- P3: Guidance URLs are fixed in code; a new or renamed guidance document needs a release.
- P3: Every part page gets a new hash daily, so real changes can't be detected by hash.
- P3: Once, after ~50 direct calls, tool calls returned "Unknown tool" while the tool list still showed them. Not reproduced in 70 calls.

## eCFR

- P2: One title that keeps failing stops all titles after it from refreshing until it's fixed (loud: the unit fails and alerts).
- P3: A refresh skipped because another sync holds the lock exits 0; verify also skips silently on a bad download, and its age isn't monitored.
- P3: No check compares the copy's per-title dates with ecfr.gov directly.
- P3: Search counts: `older_copies_dropped` counts sections, not copies, and `meta.total_count` is eCFR's raw count rather than results returned.
- P3: Reserved chapters 51 and 53 return "not a valid Title 48 chapter" instead of "reserved"; parts in a reserved range (20–21) give a generic 404.
- P3: The loader relies on its HTTP library asking for compression; eCFR now returns 406 without it.
- P3: Leftover D1 code and comments from the old setup.

## USAspending

- P2: The hosted autocompletes still go to live USAspending; moving them to the copy waits on the reference lists (in progress).
- P3: The reference download treats one agency's sub-agency page that always returns 503 as a gap (that commission has no sub-agencies).
