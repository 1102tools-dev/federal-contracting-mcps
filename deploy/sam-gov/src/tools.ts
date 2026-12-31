import {batchRequest, runBatch, MAX_BATCH_NOTICES, type BatchSpec} from "./batch.ts";
import {abbreviatedWords, agencySuggestionNote, archivedAgencyNames, archivedAgencyTriples, closestAgencyNames, currentAgencyNames, type AgencyTriple, type NameCount} from "./agency-suggest.ts";
import {FEW_MATCHES, keywordSuggestions} from "./keyword-variants.ts";
import {assumedDeadlineOffset, dataFreshness, easternDate, easternTimestamp, easternToUtcIso, isEasternOffsetAt} from "./data-freshness.ts";
import {ENTITY_TOOL, searchEntities} from "./entity-tools.ts";
import {EXCLUSION_TOOL, searchExclusions, getPublicDataStatus} from "./exclusion-tools.ts";
import {lookupNaics} from "./naics-labels.ts";
import {acrossNotices, ATTACHMENT_SEARCH_TOO_LONG, ATTACHMENT_SEARCH_UNAVAILABLE, attachmentIndexCoverage, attachmentTerms, insideNotice, insideShared, MAX_ACROSS_WORDS, MAX_INSIDE_WORDS, type Inside, type Terms} from "./attachment-search.ts";
import {
  attachmentCoverage,
  attachmentPassageContext,
  buildAttachmentManifest,
  DEFAULT_MCP_ATTACHMENT_MAX_CHARS,
  extractAttachmentFileSlice,
  fetchAttachmentBundle,
  MAX_MCP_ATTACHMENT_MAX_CHARS,
  NO_TEXT_STATUS,
  OCR_NOISY_STATUS,
  PARTLY_UNREADABLE_STATUS,
  type AttachmentsBucket,
  type RawAttachmentBundle,
  shownPlaces,
  wasCut,
} from "./attachments.ts";
import {sameSecondVersions} from "./same-second.ts";
import {changedWords} from "./word-diff.ts";

// Hosted SAM.gov tools query separate D1 mirrors of public opportunities,
// entity registrations and exclusions. No SAM.gov API key is used.

import {ToolError, unknownStateCodeError, type Database, type Statement} from "./public-types.ts";
import {archiveReachable, HistoryOriginError, originUnreachable} from "./remote-sqlite.ts";
export {ToolError, type Database} from "./public-types.ts";

type Row = Record<string, any>;
type Args = Record<string, unknown>;


export const NOTICE_TYPES = [
  "Solicitation", "Combined Synopsis/Solicitation", "Presolicitation", "Sources Sought",
  "Special Notice", "Award Notice", "Justification", "Justification and Approval (J&A)",
  "Modification/Amendment/Cancel", "Consolidate/(Substantially) Bundle", "Sale of Surplus Property",
];

/** Notice types nobody responds to; never dropped by the past-deadline filter. */
const NO_RESPONSE_TYPES = ["Award Notice", "Justification", "Justification and Approval (J&A)"];

/** Keywords match titles and descriptions; an award notice's awardee is its own field. December 2026:
 *  keywords "Ferrovial" with notice type Award Notice answered "No active or archived notices matched"
 *  though Ferrovial won N6247027C0001 ($39.9M, award notice posted 2026-12-18). */
const KEYWORD_AWARDEE_NOTE = "Keywords match notice titles and descriptions only, not the awardee field of award notices, so a vendor named only as the awardee is not found by keywords. Check awards to a vendor in USAspending (or on SAM.gov) before concluding it has none.";

/** SAM.gov's files began giving "NONE" (No Set aside used) on 2025-05-31; earlier notices with no set-aside leave
 *  the code blank. December 2026: NONE over FY2023-FY2025 counted 9,501 notices, every one posted from June 2025,
 *  while 186,439 notices posted in 2023 alone have a blank code. Most notices with no set-aside still leave it
 *  blank after that date: solicitations posted November 1 to December 20, 2026 were 7,601 blank (5,587 DLA,
 *  1,110 Navy) vs 822 NONE, so the note goes with every NONE filter, not only dates before 2025-05-31. */
export const SET_ASIDE_NONE_SINCE = "2025-05-31";
export const SET_ASIDE_NONE_NOTE = `The set-aside code NONE marks only notices that say outright that no set-aside was used, and SAM.gov's files began using it on ${SET_ASIDE_NONE_SINCE}. Most notices with no set-aside leave the code blank, before and after that date (solicitations posted November 1 to December 20, 2026: 7,601 blank, mostly DLA and Navy, vs 822 NONE), so NONE leaves them out. Group by set_aside to see the "(blank)" count (blank also covers notices that just don't say).`;

/** Notice types SAM.gov no longer posts. "Justification and Approval (J&A)" stopped in 2019 (the 77 active ones in
 *  December 2026 were posted 2017-2019; none in the 6-year archive, which has 33,507 "Justification" notices).
 *  Amendments and cancellations are posted as new versions that keep the original type, so
 *  "Modification/Amendment/Cancel" is almost unused (2 active, none archived): December 2026, that type with
 *  include_archived over 2025 answered "No active or archived notices matched". */
export const LEGACY_JA_NOTE = "SAM.gov stopped posting the type \"Justification and Approval (J&A)\" in 2019; justifications since then use \"Justification\". Add Justification to notice_types to include them.";
/** The reverse: "Justification" leaves out the 77 active "Justification and Approval (J&A)" notices (December 2026,
 *  posted 2017-2019 and still active). Filters stay exact, as SAM.gov's own type filter is; the note says so. */
export const JUSTIFICATION_JA_NOTE = "SAM.gov's older type \"Justification and Approval (J&A)\" (used until 2019; some of those notices are still active) is a separate type, so \"Justification\" leaves them out. Add \"Justification and Approval (J&A)\" to notice_types to include them.";
export const LEGACY_MOD_NOTE = "SAM.gov posts amendments and cancellations as new versions of the original notice, which keep its type, so \"Modification/Amendment/Cancel\" is almost never used. Use include_earlier_versions to see amendments; cancellations usually appear as a new version titled \"Cancelled\" or \"Cancellation\" (SAM.gov's files carry no cancelled flag).";

/** Archived notices posted before the retention cutoff are pruned, so a posted-date range reaching back past it
 *  counts only notices still active. December 2026: posted 2020-06-01..2020-11-30 with include_archived answered
 *  55 notices (SAM.gov's archive files hold tens of thousands), and FY2021 justifications by month gave
 *  October 1, November 1, December 95. */
export function preWindowNote(args: Args, cutoff: string | null | undefined, windowLabel: string, earliestMonth?: string | null): string | undefined {
  if (!cutoff) return undefined;
  const from = date(args, "posted_from"), to = date(args, "posted_to");
  const reachesBack = from !== undefined ? from < cutoff
    : (to !== undefined && to < cutoff) || (earliestMonth != null && earliestMonth <= cutoff.slice(0, 7));
  if (!reachesBack) return undefined;
  return `The ${windowLabel} archive keeps notices posted on or after ${cutoff} (the start moves forward daily). Matches posted ${from !== undefined ? `from ${from} ` : ""}before ${cutoff} are only the few notices still active, so counts for those dates fall far short of what SAM.gov posted; set posted_from to ${cutoff} or later for complete counts.`;
}

export const SET_ASIDE_CODES = [
  "SBA", "SBP", "8A", "8AN", "HZC", "HZS", "SDVOSBC", "SDVOSBS", "WOSB", "WOSBSS", "EDWOSB",
  "EDWOSBSS", "VSA", "VSS", "ISBEE", "IEE", "BICiv", "LAS", "ESB", "NONE",
];

const GROUPS: Record<string, string> = {
  agency: "department",
  sub_tier: "sub_tier",
  office: "office",
  naics: "naics_code",
  psc: "psc_code",
  set_aside: "set_aside_code",
  notice_type: "notice_type",
  place_of_performance_state: "pop_state",
  office_state: "office_state",
  posted_month: "substr(posted_date, 1, 7)",
};

const SOURCE = "SAM.gov public Contract Opportunities file (ContractOpportunitiesFullCSV.csv)";
const ARCHIVED_SOURCE = "SAM.gov public Contract Opportunities daily and archived files (ContractOpportunitiesFullCSV.csv, FY archived extracts)";
const DATE = /^\d{4}-\d{2}-\d{2}$/;
const NOTICE_ID = /^[0-9a-f]{32}$/i;

const READ_ONLY = {readOnlyHint: true, destructiveHint: false, openWorldHint: false};
const dateField = (description: string) => ({type: "string", pattern: "^\\d{4}-\\d{2}-\\d{2}$", description});
/** Most NAICS or PSC codes one filter takes. */
const MAX_CODES = 50;
/** Furthest a page of results may start or end: active notices (about 22,000 in all), and with the archive included. */
const MAX_OFFSET = 25_000, MAX_ARCHIVED_FETCH_WINDOW = 5_000;
const codeList = (description: string) => ({type: "array", items: {type: "string"}, maxItems: MAX_CODES, description});

const FILTERS = {
  keywords: {type: "string", maxLength: 300, description: "Words that must all appear in the title or full description. Put exact phrases in double quotes, e.g. zero trust \"cloud migration\". Word endings are matched loosely (bridge matches bridges). Put a minus or NOT before a word or quoted phrase to leave it out, e.g. cybersecurity -hardware."},
  notice_types: {type: "array", items: {type: "string", enum: NOTICE_TYPES}, description: "Current notice types to include. Omit for all types."},
  naics_codes: codeList("NAICS codes or prefixes (2 to 6 digits); a prefix such as 5415 matches every code under it."),
  psc_codes: codeList("Product and service codes or prefixes, e.g. D3 or R425."),
  set_aside_codes: {type: "array", items: {type: "string", enum: SET_ASIDE_CODES}, description: "SAM.gov set-aside codes, e.g. SBA (total small business), 8A, SDVOSBC, WOSB, HZC. NONE means the notice says no set-aside was used."},
  agency: {type: "string", maxLength: 200, description: "Text matched against the department, sub-tier, and office names, e.g. Army, Veterans Affairs, NSWC Dahlgren. Field activities post under their own office names, so a command name matches only its headquarters office (NAVSEA matches NAVSEA HQ, not NSWC or NUWC offices)."},
  place_of_performance_state: {type: "string", pattern: "^[A-Za-z]{2}$", description: "Two-letter state code for the place of performance. Most notices leave the place of performance blank, so results also report how many more notices have a contracting office in that state (see office_state)."},
  office_state: {type: "string", pattern: "^[A-Za-z]{2}$", description: "Two-letter state code of the contracting office. Filled in on nearly every notice, but an office's state is not always where the work happens."},
  solicitation_number: {type: "string", maxLength: 100, description: "Solicitation number, matched with or without its dashes."},
  posted_from: dateField("Earliest posted date, YYYY-MM-DD."),
  posted_to: dateField("Latest posted date, YYYY-MM-DD."),
  deadline_from: dateField("Earliest response deadline date, YYYY-MM-DD, in the deadline's own time zone."),
  deadline_to: dateField("Latest response deadline date, YYYY-MM-DD."),
  include_past_deadlines: {type: "boolean", default: false, description: "Include notices whose response deadline has already passed and undated active notices posted over a year ago. SAM.gov keeps some notices active indefinitely after closing or without an archive date; by default they are left out. Award notices and justifications are included until their archive date, even when they list a past deadline, and so are undated notices posted within the past year."},
  include_earlier_versions: {type: "boolean", default: false, description: "Include earlier versions of amended notices. SAM.gov's file lists every version of a notice as its own row; by default only the latest version of each is included."},
  include_archived: {type: "boolean", default: false, description: "Include archived notices from the rolling 6-year history window in addition to active notices. Setting include_archived to true also includes past-deadline notices unless deadline_from is set."},
};

/** The filters of search_attachments: its keywords are for the attachments, and solicitation_number names the notices to search. */
const {keywords: _keywords, solicitation_number: _number, ...NOTICE_FILTERS} = FILTERS;
const ATTACHMENT_FILTERS = {
  ...NOTICE_FILTERS,
  place_of_performance_state: {...FILTERS.place_of_performance_state, description: "Two-letter state code for the place of performance. Most notices leave the place of performance blank, so try office_state too."},
  include_archived: {...FILTERS.include_archived, description: "Include notices archived since their attachments were read, in addition to active notices. Setting include_archived to true also includes past-deadline notices unless deadline_from is set."},
};

/** Passages shown of each attachment, and the fewest there is room for from all of them: three attachments' worth, if more are asked for of each. */
const DEFAULT_PASSAGES = 20, PASSAGES_SHOWN = 60;

export const TOOLS = [
  {
    name: "search_opportunities",
    description: "Search SAM.gov contract opportunity notices: solicitations, combined synopses, presolicitations, sources sought, special notices, award notices, and justifications.\n\nAll filters combine. Keyword search covers titles and full descriptions. By default, searches active notices only, shows only the latest version of each amended notice, and leaves out notices whose response deadline has passed as well as undated notices posted over a year ago (award notices and justifications are kept until their archive date). Set include_past_deadlines to true to include other active past-deadline or older undated notices, or set include_archived to true to search across both active notices and archived notices from the rolling 6-year history window (useful for prior solicitations, past sole-source J&As, award notices, and market research). Results are sorted by soonest deadline, newest posted date, or keyword relevance, up to 100 notices per call with the total match count; use offset to page. Use get_opportunity for a notice's full description, contacts, related notices, change history, and extracted attachment text.\n\nData comes from SAM.gov's public daily and archived files, not live SAM.gov. Keyword search covers notice titles and descriptions; use get_opportunity to read extracted text from active SAM.gov attachments in a rolling 90-day window.",
    inputSchema: {
      type: "object",
      properties: {
        ...FILTERS,
        sort: {type: "string", enum: ["deadline", "newest", "relevance"], default: "deadline", description: "deadline (default for active-only searches): soonest upcoming response deadline first, with award notices, justifications, and undated notices after by newest posted date. newest (default when include_archived is true without keywords): most recently posted first. relevance (default when include_archived is true with keywords): best keyword match first (needs keywords)."},
        limit: {type: "integer", minimum: 1, maximum: 100, default: 25},
        offset: {type: "integer", minimum: 0, maximum: MAX_OFFSET, default: 0},
      },
      additionalProperties: false,
    },
    annotations: {title: "Search Opportunities", ...READ_ONLY},
  },
  {
    name: "get_opportunity",
    description: "Get one SAM.gov notice in full: description, response deadline, set-aside, NAICS and PSC codes, place of performance, contracting office, points of contact, award details for award notices, and the public sam.gov link. Automatically checks both active notices and the rolling 6-year archive, lists related active and archived notices sharing the same solicitation number (earlier stages, amendments, or awards), and includes tracked field, description, and version-to-version changes when available.\n\nPass the 32-character notice ID from search results, or a solicitation number (returns its most recently posted current active notice when one exists, or the latest archived notice when archived, preferring solicitations over award notices and justifications). When extracted solicitation attachments are available, returns a lightweight attachments manifest; pass attachment_index or attachment_filename (with optional attachment_offset and attachment_max_chars) to read extracted text for a specific file in chunks. To pull several notices, pass notice_ids or solicitation_numbers (up to 5) in one call instead of one call per notice. Extracted text is a reading aid. Pages read by OCR are labeled, and checked boxes on scanned or flattened forms are not read. Confirm figures and selections in the original file on SAM.gov.",
    inputSchema: {
      type: "object",
      properties: {
        notice_id: {type: "string", pattern: "^[0-9a-fA-F]{32}$", description: "32-character SAM.gov notice ID."},
        solicitation_number: {type: "string", maxLength: 100, description: "Solicitation number, used when notice_id is not given."},
        notice_ids: {type: "array", items: {type: "string", pattern: "^[0-9a-fA-F]{32}$"}, minItems: 1, maxItems: MAX_BATCH_NOTICES, description: `Several notice IDs in one call (up to ${MAX_BATCH_NOTICES}), answered in order under lookups. Each notice comes back in full with its attachments manifest but no attachment text; read attachment text with a single notice_id call.`},
        solicitation_numbers: {type: "array", items: {type: "string", maxLength: 100}, minItems: 1, maxItems: MAX_BATCH_NOTICES, description: `Several solicitation numbers in one call (up to ${MAX_BATCH_NOTICES}), each resolved like solicitation_number. No attachment text in a bundled call.`},
        attachment_index: {type: "integer", minimum: 0, description: "0-based index from the attachments manifest to read extracted text for one attachment."},
        attachment_filename: {type: "string", maxLength: 300, description: "Filename from the attachments manifest to read extracted text for one attachment."},
        attachment_offset: {type: "integer", minimum: 0, default: 0, description: "Character offset into the selected attachment's extracted text (default 0)."},
        attachment_max_chars: {type: "integer", minimum: 100, maximum: MAX_MCP_ATTACHMENT_MAX_CHARS, default: 12000, description: "Maximum characters of extracted attachment text to return per call (default 12000, max 50000)."},
      },
      additionalProperties: false,
    },
    annotations: {title: "Get Opportunity", ...READ_ONLY},
  },
  {
    name: "search_attachments",
    description: "Search the text of the files attached to SAM.gov notices: solicitations, statements of work, instructions, forms and other documents. Use it for details that titles and descriptions leave out, e.g. site visits, period of performance, liquidated damages or insurance requirements. Results can be limited by agency, NAICS and product or service codes, set-aside, notice type, state, and posted and response dates.\n\nResults are notices, best match first, each with its best-matching attachments, a snippet around the match, and where it is; same_wording is how many other notices were found with the same words around the match, as with a standard clause. To check one notice's attachments for several words at once, pass its notice_id or solicitation_number: the answer then gives the passages in each attachment that have any of them, with the page or sheet where the file has them, and says which words were not found. To read on, call get_opportunity with the notice_id, attachment_index set to the attachment's attachment_index, and attachment_offset set to its match_offset.\n\nOnly attachment text is searched, and many notices have none; use search_opportunities for titles and descriptions. Attachments are read for active notices in a rolling 90-day window.",
    inputSchema: {
      type: "object",
      properties: {
        keywords: {type: "string", maxLength: 300, description: "Words that must all appear in one attachment, anywhere in it; with notice_id or solicitation_number, each word or phrase is looked for separately. Put phrases in double quotes, e.g. \"period of performance\". A word finds only itself, and with notice_id or solicitation_number its plural or singular too (for a word in all capitals, e.g. DOE, not its plural); for all its endings end it with *, e.g. subcontract*. The symbols +, #, %, $, & and @, and a dot in front of a word, must be in the text as typed, e.g. C++, 50% or .NET (not ASP.NET). Put a minus or NOT before a word or quoted phrase to leave out attachments that have it, e.g. travel -lodging; with notice_id or solicitation_number, it leaves out passages."},
        notice_id: {type: "string", pattern: "^[0-9a-fA-F]{32}$", description: "Search only this notice's attachments: its 32-character SAM.gov notice ID, from search_opportunities or an earlier answer."},
        solicitation_number: {type: "string", maxLength: 100, description: "Search only the attachments of notices with this solicitation number, matched with or without its dashes and an ending such as _1. Used when notice_id is not given."},
        max_passages: {type: "integer", minimum: 1, maximum: 100, default: DEFAULT_PASSAGES, description: `Most passages to return from each attachment. Works only with notice_id or solicitation_number. Default ${DEFAULT_PASSAGES}.`},
        ...ATTACHMENT_FILTERS,
        limit: {type: "integer", minimum: 1, maximum: 50, default: 10, description: "Notices per call, 1 to 50."},
        offset: {type: "integer", minimum: 0, maximum: MAX_OFFSET, default: 0, description: "Matches to skip, for paging: use the next_offset of the previous answer."},
      },
      required: ["keywords"],
      additionalProperties: false,
    },
    annotations: {title: "Search Notice Attachments", ...READ_ONLY},
  },
  {
    name: "summarize_opportunities",
    description: "Count SAM.gov notices grouped by agency, sub-tier, office, NAICS, PSC, set-aside, notice type, place-of-performance state, contracting office state, or posted month. Accepts the same filters as search_opportunities, e.g. counts of open solicitations under one NAICS by set-aside, or set include_archived to true to count across both active notices and the rolling 6-year archive (e.g. which agencies posted the most sources sought notices or sole-source justifications over the past year or the rolling 6-year window, which starts 6 years before today, so the oldest fiscal year in it is only partly covered).",
    inputSchema: {
      type: "object",
      properties: {
        group_by: {type: "string", enum: Object.keys(GROUPS), description: "Field to group counts by."},
        ...FILTERS,
        top: {type: "integer", minimum: 1, maximum: 100, default: 25, description: "Number of groups to return, largest first. For posted_month, the most recent months, in month order."},
      },
      required: ["group_by"],
      additionalProperties: false,
    },
    annotations: {title: "Summarize Opportunities", ...READ_ONLY},
  },
  {
    name: "get_data_status",
    description: "Report source file names and dates, load times, row counts, 6-year history and 90-day active attachment coverage, and limitations for public opportunities, entity registrations and exclusions. Includes opportunity counts by type, archived history coverage, and last-load changes. Use it to judge how current results are.",
    inputSchema: {type: "object", properties: {}, additionalProperties: false},
    annotations: {title: "Get Data Status", ...READ_ONLY},
  },
  ENTITY_TOOL,
  EXCLUSION_TOOL,
];
const argsOf = (name: string) => Object.keys(TOOLS.find(tool => tool.name === name)!.inputSchema.properties);
const SEARCH_ARGS = argsOf("search_opportunities"), SUMMARY_ARGS = argsOf("summarize_opportunities"), ATTACHMENT_SEARCH_ARGS = argsOf("search_attachments");

// ---------- argument helpers ----------

function str(args: Args, key: string, max = 300): string | undefined {
  const value = args[key];
  if (value === undefined || value === null || value === "") return undefined;
  if (typeof value !== "string") throw new ToolError(`${key} must be a string.`);
  const trimmed = value.trim();
  if (trimmed.length > max) throw new ToolError(`${key} is longer than ${max} characters.`);
  return trimmed || undefined;
}

function date(args: Args, key: string): string | undefined {
  const value = str(args, key, 10);
  if (value === undefined) return undefined;
  const parsed = new Date(value + "T00:00:00Z");
  if (!DATE.test(value) || Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== value) {
    throw new ToolError(`${key} must be a real date in YYYY-MM-DD form.`);
  }
  return value;
}

function int(args: Args, key: string, fallback: number, min: number, max: number): number {
  const value = args[key];
  if (value === undefined || value === null) return fallback;
  const n = typeof value === "string" && /^\d+$/.test(value) ? Number(value) : value;
  if (typeof n !== "number" || !Number.isInteger(n) || n < min || n > max) {
    throw new ToolError(`${key} must be a whole number from ${min} to ${max}.`);
  }
  return n;
}

function list(args: Args, key: string, pattern: RegExp, hint: string, allowed?: string[]): string[] {
  let value = args[key];
  if (value === undefined || value === null || value === "") return [];
  if (typeof value === "string") value = value.split(",");
  if (!Array.isArray(value)) throw new ToolError(`${key} must be a list.`);
  if (value.length > MAX_CODES) throw new ToolError(`${key} accepts at most ${MAX_CODES} values.`);
  return [...new Set(value.map(item => {
    const text = String(item).trim();
    const match = allowed?.find(a => a.toLowerCase() === text.toLowerCase()) ?? text;
    if (allowed ? !allowed.includes(match) : !pattern.test(match)) throw new ToolError(`${key}: ${JSON.stringify(text)} is not ${hint}.`);
    return allowed ? match : match.toUpperCase();
  }))];
}

function bool(args: Args, key: string): boolean {
  const value = args[key];
  if (value === undefined || value === null) return false;
  if (typeof value === "boolean") return value;
  if (value === "true" || value === "false") return value === "true";
  throw new ToolError(`${key} must be true or false.`);
}

function unknownKeys(args: Args, allowed: string[]) {
  const extra = Object.keys(args).filter(k => !allowed.includes(k));
  if (extra.length) throw new ToolError(`Unknown argument${extra.length > 1 ? "s" : ""}: ${extra.join(", ")}. Allowed: ${allowed.join(", ")}.`);
}

function parsedList(args: Args, key: string): string[] {
  const value = args[key];
  if (value === undefined || value === null || value === "") return [];
  if (typeof value === "string") return value.split(",").map(s => s.trim()).filter(Boolean);
  return Array.isArray(value) ? value.map(item => String(item).trim()).filter(Boolean) : [];
}

const LETTER_DIGIT_JOIN = /(?<=\p{L})(?=\p{N})|(?<=\p{N})(?=\p{L})/u;

/** The keyword index splits words at punctuation only, so "C130" and "C-130" (indexed as "c" "130") are
 *  different words: December 2026, "C130" matched 214 notices and "C-130" 1,497; "F35" 3 and "F-35" 8;
 *  "COVID19" none and "COVID-19" 9, with no hint either way. Returns the other spelling of a bare word: a
 *  letter-digit code split at its letter-digit boundaries ("C130" -> "C 130"), or a hyphenated one whose
 *  every break is between a letter and a digit joined up ("C-130" -> "C130"). A split that would leave the
 *  English word "a" or "i" on its own ("8A" -> "8 a" matches "8 a.m.") is not made, and neither is one that
 *  leaves a one-letter part next to a one-digit part: "B 2" is mostly "(b)(2)" citations and "2.2. B"
 *  outlines (archive: "B2" 1,047 notices, split spelling +15,898), "E2" "(e)(2)", "5G" "5.g.", "M4" "M.4".
 *  A hyphenated word whose parts are all letters, two or more each, also matches the joined word:
 *  "sub-contractor" found 6,826 archived notices and "subcontractor" 129,443. */
function otherSpelling(parts: string[], word: string | undefined): string[] | undefined {
  if (parts.length === 1) {
    const split = parts[0].split(new RegExp(LETTER_DIGIT_JOIN.source, "gu"));
    if (split.length < 2 || split.some(p => /^[ai]$/i.test(p))) return undefined;
    if (split.some((p, i) => i > 0 && p.length === 1 && split[i - 1].length === 1)) return undefined;
    return split;
  }
  const bare = word?.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "") ?? "";
  if (/^\p{L}{2,}(?:-\p{L}{2,})+$/u.test(bare)) return [parts.join("")];
  for (let i = 1; i < parts.length; i++) {
    if (!LETTER_DIGIT_JOIN.test(parts[i - 1].slice(-1) + parts[i][0])) return undefined;
  }
  return [parts.join("")];
}

/** An aircraft-style designator typed bare: 1-3 letters, an optional dash, 1-4 digits ("C-130", "F35", "KC-135",
 *  "MQ-9"). A one-letter, one-digit code ("B2", "E-2") is left to otherSpelling's rules. */
const DESIGNATOR = /^(\p{L}{1,3})-?(\p{N}{1,4})$/u;
/** No "s": the porter tokenizer reads "130s" as "130", so the plural is already the designator itself (and
 *  "B 52s" would bring back the "(b) 52.212" citations). */
const VARIANT_LETTERS = "abcdefghijklmnopqrtuvwxyz";

/** FAR clause numbers 52.200-52.253: "(b) 52.212-4" is indexed as "b 52 212 4", so the split spelling of "B52"
 *  matched clause citations (6-year archive: 3,765 of the 4,868 latest notices "B52" found cite one this way;
 *  none of those 3,765 says bomber or Stratofortress). */
const FAR_CLAUSE_SECTIONS = Array.from({length: 54}, (_, i) => String(200 + i));

/** The keyword's designator search: as typed, its other spelling, and each of those followed by one variant
 *  letter. The index reads "C-130J" as "c" "130j", so "C-130" missed "C-130J" and "C-130H" (6-year archive: 1,612
 *  latest notices, 2,038 with the variants) and "F-35" missed "F-35A". The Explorer read the number as a prefix,
 *  which also took longer numbers ("C17" matched "U.S.C. 1792") and was not symmetric (C17 3,049, C-17 3,196);
 *  the variant letters are listed instead, so C17 and C-17 match the same notices. A one-letter "52" split
 *  ("B 52") leaves out "(b) 52.212"-style clause citations. Undefined for any other keyword. */
function designatorTerm(parts: string[], other: string[] | undefined, word: string | undefined): string | undefined {
  const bare = word?.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "") ?? "";
  const m = DESIGNATOR.exec(bare);
  if (!m || (m[1].length === 1 && m[2].length === 1)) return undefined;
  const forms = [parts, ...(other ? [other] : [])];
  const out: string[] = [];
  for (const form of forms) {
    const base = form.join(" ");
    if (form.length === 2 && form[0].length === 1 && form[1] === "52") {
      out.push(`("${base}" NOT (${FAR_CLAUSE_SECTIONS.map(s => `"${base} ${s}"`).join(" OR ")}))`);
    } else {
      out.push(`"${base}"`);
    }
  }
  for (const form of forms) {
    const base = form.join(" ");
    for (const letter of VARIANT_LETTERS) out.push(`"${base}${letter}"`);
  }
  return `(${out.join(" OR ")})`;
}

/** A dash (or minus sign) right before a word or quoted phrase, at the start of keywords or after a space. */
const LEADING_MINUS = /^[-\u2212\u2013\u2014]+(?=[^\s-\u2212\u2013\u2014])/;
const SENTENCE_NOT_NOTE = "NOT was read as part of a sentence in keywords, so no word was left out for it. To leave out a word, write -word or NOT word.";
/** NOT in a sentence ("THIS IS NOT A SOLICITATION", "DO NOT BID"), not a word to leave out. */
const SENTENCE_NOT_BEFORE = /^(?:DO|DOES|DID|IS|ARE|WAS|WILL|SHALL|MAY|MUST|CAN|SHOULD)$/i;
const SMALL_WORD = /^(?:an?|the|of|for|to|in|on|at|by|with|from|and)$/i;

/** Turn user keywords into an FTS5 query: every word and quoted phrase must match, and a word or phrase after a
 *  minus or NOT must not ("cybersecurity -hardware" required "hardware" until December 2026: 2,765 notices, the
 *  same as "cybersecurity hardware"). A minus inside a word is part of it ("W912CN-27-Q-A011", "follow-on"). */
function parseFtsQuery(
  keywords: string,
  opts: {keepOperatorWords?: boolean; prefixDigitTokens?: boolean} = {},
): {match: string | undefined; droppedOperators: string[]; strippedTokens: string[]; excluded: string[]; exclusionNotes: string[]} {
  const wanted: {term: string; text: string}[] = [];
  const left: {term: string; text: string; minus: boolean}[] = [];
  const droppedOperators: string[] = [];
  const strippedTokens: string[] = [];
  const exclusionNotes: string[] = [];
  const say = (note: string) => {if (!exclusionNotes.includes(note)) exclusionNotes.push(note);};
  let not = false, group = false, previous = "";
  // NOT (a OR b) and -(a b) leave out each word inside; other parentheses are dropped with the punctuation.
  const input = opts.keepOperatorWords ? keywords
    : keywords.replace(/(?<!\S)(?:NOT\s*|[-\u2212\u2013\u2014]+)\(([^()]*)\)/g, "NOT ( $1 ) ");
  for (const [, dash, phrase, typed] of input.matchAll(/(?:(?<!\S)([-\u2212\u2013\u2014]+))?"([^"]*)"|(\S+)/g)) {
    // The Explorer and saved alerts offer no exclusion: they search every word.
    let minus = !opts.keepOperatorWords && (phrase !== undefined ? Boolean(dash) : LEADING_MINUS.test(typed));
    const word = phrase === undefined && minus ? typed.replace(LEADING_MINUS, "") : typed;
    if (not && typed === "(") [group, not] = [true, false];
    else if (typed === ")") group = false;
    const text = (phrase ?? word).replace(/[^\p{L}\p{N}\s]+/gu, " ").trim();
    if (!text) continue;
    const before = previous;
    previous = phrase === undefined ? text : "";
    if (!opts.keepOperatorWords && phrase === undefined && text === "NOT") {
      if (SENTENCE_NOT_BEFORE.test(before)) say(SENTENCE_NOT_NOTE);
      else not = true;
      continue;
    }
    if (not && phrase === undefined && /^(?:an?|the)$/i.test(text)) {
      not = false;
      say(SENTENCE_NOT_NOTE);
    }
    // The MCP tool drops upper-case operator words (models often write "a AND b");
    // the Explorer offers no boolean search, so it searches them as words.
    if (!phrase && !opts.keepOperatorWords && /^(AND|OR|NOT|NEAR)$/.test(text)) {
      if (text !== "AND" && !group && !droppedOperators.includes(text)) droppedOperators.push(text);
      continue;
    }
    if (minus && !not && !group && phrase === undefined && /^\p{N}/u.test(text)) {
      // "F -35", "-20 degrees": a number to look for, as before.
      say(`${JSON.stringify(typed)} was read as ${JSON.stringify(text)}, a number to look for; write NOT ${word} to leave it out.`);
      minus = false;
    }
    const excluded = minus || not || group;
    const minusOnly = minus && !not && !group;
    not = false;
    const add = (term: string) => {
      if (excluded) left.push({term, text, minus: minusOnly});
      else wanted.push({term, text});
    };
    if (!excluded && !phrase && word && /[^\p{L}\p{N}\s]/u.test(word) && text.length === 1 && word.length > 1) {
      if (!strippedTokens.includes(word)) strippedTokens.push(word);
    }
    // A bare compound code with a digit also matches longer forms: "F-35" finds "F-35A".
    // Only when the last part has 2+ characters: a one-character prefix ("1=1" -> "1"*)
    // expands to a huge share of the index and times out.
    const parts = text.split(/\s+/);
    const other = phrase ? undefined : otherSpelling(parts, word);
    const designator = phrase ? undefined : designatorTerm(parts, other, word);
    if (designator) {
      add(designator);
      continue;
    }
    const prefixFor = (p: string[]) => !phrase && opts.prefixDigitTokens && p.length > 1 && /\p{N}/u.test(text) &&
      p[p.length - 1].length >= 2 ? "*" : "";
    const term = `"${parts.join(" ")}"${prefixFor(parts)}`;
    add(other ? `(${term} OR "${other.join(" ")}"${prefixFor(other.length > 1 ? other : parts)})` : term);
  }
  if (not) say("NOT was ignored at the end of keywords: no word follows it.");
  // A pasted title ("Medical Supplies -Medical Gloves", "Repairs -The Annex"): a word asked for as well, or a small
  // word, is not one to leave out.
  const same = (a: {text: string}, b: {text: string}) => a.text.toLowerCase() === b.text.toLowerCase();
  const out = left.filter(t => {
    if (!t.minus || !(SMALL_WORD.test(t.text) || wanted.some(w => same(w, t)))) return true;
    if (!wanted.some(w => same(w, t))) wanted.push(t);
    return false;
  });
  if (out.length && !wanted.length) throw new ToolError("keywords only says what to leave out. Add at least one word to look for, e.g. cybersecurity -hardware.");
  const terms = wanted.map(t => t.term);
  const excluded = [...new Set(out.map(t => t.text))];
  if (excluded.length) say(`Notices that mention ${excluded.map(t => JSON.stringify(t)).join(" or ")} in the title or description were left out, with those that hold a word of the same root.`);
  // FTS5 does not take an implicit AND next to a parenthesized group: '("c130" OR "c 130") "x"' is a syntax error.
  const joiner = terms.some(t => t.startsWith("(")) ? " AND " : " ";
  const match = terms.length ? terms.join(joiner) : undefined;
  // One NOT over all of them: a chain of NOTs nests, and FTS5 limits the depth.
  return {match: match && out.length ? `(${match}) NOT (${[...new Set(out.map(t => t.term))].join(" OR ")})` : match,
    droppedOperators, strippedTokens, excluded, exclusionNotes};
}

export function ftsQuery(
  keywords: string,
  opts: {keepOperatorWords?: boolean; prefixDigitTokens?: boolean} = {},
): string | undefined {
  return parseFtsQuery(keywords, opts).match;
}

// ---------- query building ----------

interface Query {
  from: string;
  where: string[];
  params: unknown[];
  fts: boolean;
  notes: string[];
  /** Where the archive-day rule (notArchivedOnSamClause) sits in where and params, when the search applies it. */
  archiveCut?: {where: number; param: number};
}

interface QueryOptions {
  archivedTable?: boolean;
  includeArchivedMode?: boolean;
}

/** Whole-input federal agency acronym expansions to canonical SAM.gov spellings.
 *  Prevents zero-hit acronyms (DHS, USACE, USPS) and false substring collisions
 *  (EPA -> D[EPA]RTMENT, ICE -> SERV[ICE]S, IRS -> AFFA[IRS], ED -> UNIT[ED],
 *  SBA -> CARL[SBA]D, DOS -> BARBA[DOS], DOC -> MO[DOC]). */
const AGENCY_ACRONYM_MAP: Record<string, string | readonly string[]> = {
  // Top-15 precomputed department rollup keys (exact canonical SAM.gov strings)
  DOD: "DEPT OF DEFENSE",
  VA: "VETERANS AFFAIRS, DEPARTMENT OF",
  DOI: "INTERIOR, DEPARTMENT OF THE",
  DHS: "HOMELAND SECURITY, DEPARTMENT OF",
  USDA: "AGRICULTURE, DEPARTMENT OF",
  HHS: "HEALTH AND HUMAN SERVICES, DEPARTMENT OF",
  DOJ: "JUSTICE, DEPARTMENT OF",
  GSA: "GENERAL SERVICES ADMINISTRATION",
  DOS: "STATE, DEPARTMENT OF",
  DOC: "COMMERCE, DEPARTMENT OF",
  DOE: "ENERGY, DEPARTMENT OF",
  NASA: "NATIONAL AERONAUTICS AND SPACE ADMINISTRATION",
  DOT: "TRANSPORTATION, DEPARTMENT OF",
  EPA: "ENVIRONMENTAL PROTECTION AGENCY",
  TREASURY: "TREASURY, DEPARTMENT OF THE",
  // Other canonical SAM.gov departments
  USAID: "AGENCY FOR INTERNATIONAL DEVELOPMENT",
  GPO: "UNITED STATES GOVERNMENT PUBLISHING OFFICE",
  USPS: "POSTAL SERVICE",
  DOL: "LABOR, DEPARTMENT OF",
  SSA: "SOCIAL SECURITY ADMINISTRATION",
  HUD: "HOUSING AND URBAN DEVELOPMENT, DEPARTMENT OF",
  ED: "EDUCATION, DEPARTMENT OF",
  NRC: "NUCLEAR REGULATORY COMMISSION",
  SEC: "SECURITIES AND EXCHANGE COMMISSION",
  NSF: "NATIONAL SCIENCE FOUNDATION",
  FCC: "FEDERAL COMMUNICATIONS COMMISSION",
  OPM: "OFFICE OF PERSONNEL MANAGEMENT",
  SBA: "SMALL BUSINESS ADMINISTRATION",
  // Canonical SAM.gov sub_tier / office spellings
  DLA: "DEFENSE LOGISTICS AGENCY",
  USN: "DEPT OF THE NAVY",
  USAF: "DEPT OF THE AIR FORCE",
  USCG: "US COAST GUARD",
  BOP: "FEDERAL PRISON SYSTEM / BUREAU OF PRISONS",
  NPS: "NATIONAL PARK SERVICE",
  IHS: "INDIAN HEALTH SERVICE",
  NIH: "NATIONAL INSTITUTES OF HEALTH",
  NOAA: "NATIONAL OCEANIC AND ATMOSPHERIC ADMINISTRATION",
  USGS: "US GEOLOGICAL SURVEY",
  DISA: "DEFENSE INFORMATION SYSTEMS AGENCY (DISA)",
  NIST: "NATIONAL INSTITUTE OF STANDARDS AND TECHNOLOGY",
  DHA: "DEFENSE HEALTH AGENCY (DHA)",
  FAA: "FEDERAL AVIATION ADMINISTRATION",
  CDC: "CENTERS FOR DISEASE CONTROL AND PREVENTION",
  CBP: "US CUSTOMS AND BORDER PROTECTION",
  FDA: "FOOD AND DRUG ADMINISTRATION",
  FEMA: "FEDERAL EMERGENCY MANAGEMENT AGENCY",
  FBI: "FEDERAL BUREAU OF INVESTIGATION",
  DARPA: "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)",
  ICE: "US IMMIGRATION AND CUSTOMS ENFORCEMENT",
  IRS: "INTERNAL REVENUE SERVICE",
  TSA: "TRANSPORTATION SECURITY ADMINISTRATION",
  CMS: "CENTERS FOR MEDICARE AND MEDICAID SERVICES",
  // USACE districts live under DEPT OF THE ARMY with ENDIST / US ARMY ENGINEER offices
  USACE: ["ENDIST", "US ARMY ENGINEER", "CORPS OF ENGINEERS", "USACE"],
};

/** 23 verified 100.00%-parity SAM.gov sub_tier values (exact `sub_tier = ?` matches the
 *  exact same rows as 3-column LIKE across active, archived, and changes tables). */
const CANONICAL_SUB_TIERS = new Set<string>([
  "DEPT OF THE ARMY",
  "DEFENSE LOGISTICS AGENCY",
  "DEPT OF THE NAVY",
  "DEPT OF THE AIR FORCE",
  "US COAST GUARD",
  "FEDERAL PRISON SYSTEM / BUREAU OF PRISONS",
  "INDIAN HEALTH SERVICE",
  "NATIONAL INSTITUTES OF HEALTH",
  "NATIONAL OCEANIC AND ATMOSPHERIC ADMINISTRATION",
  "US GEOLOGICAL SURVEY",
  "DEFENSE INFORMATION SYSTEMS AGENCY (DISA)",
  "NATIONAL INSTITUTE OF STANDARDS AND TECHNOLOGY",
  "DEFENSE HEALTH AGENCY (DHA)",
  "CENTERS FOR DISEASE CONTROL AND PREVENTION",
  "US CUSTOMS AND BORDER PROTECTION",
  "FOOD AND DRUG ADMINISTRATION",
  "FEDERAL EMERGENCY MANAGEMENT AGENCY",
  "FEDERAL BUREAU OF INVESTIGATION",
  "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)",
  "US IMMIGRATION AND CUSTOMS ENFORCEMENT",
  "INTERNAL REVENUE SERVICE",
  "TRANSPORTATION SECURITY ADMINISTRATION",
  "CENTERS FOR MEDICARE AND MEDICAID SERVICES",
]);

/** Office-level agency acronyms with verified 100.00% containment under a single parent sub_tier. */
const OFFICE_AGENCY_PARENT_SUB_TIER: Record<string, string> = {
  NAVFAC: "DEPT OF THE NAVY",
  AFMC: "DEPT OF THE AIR FORCE",
  USACE: "DEPT OF THE ARMY",
};

const CANONICAL_DEPARTMENTS = new Set<string>([
  "DEPT OF DEFENSE",
  "VETERANS AFFAIRS, DEPARTMENT OF",
  "INTERIOR, DEPARTMENT OF THE",
  "HOMELAND SECURITY, DEPARTMENT OF",
  "AGRICULTURE, DEPARTMENT OF",
  "HEALTH AND HUMAN SERVICES, DEPARTMENT OF",
  "JUSTICE, DEPARTMENT OF",
  "GENERAL SERVICES ADMINISTRATION",
  "STATE, DEPARTMENT OF",
  "COMMERCE, DEPARTMENT OF",
  "ENERGY, DEPARTMENT OF",
  "NATIONAL AERONAUTICS AND SPACE ADMINISTRATION",
  "TRANSPORTATION, DEPARTMENT OF",
  "ENVIRONMENTAL PROTECTION AGENCY",
  "TREASURY, DEPARTMENT OF THE",
  "AGENCY FOR INTERNATIONAL DEVELOPMENT",
  "UNITED STATES GOVERNMENT PUBLISHING OFFICE",
  "POSTAL SERVICE",
  "LABOR, DEPARTMENT OF",
  "SOCIAL SECURITY ADMINISTRATION",
  "HOUSING AND URBAN DEVELOPMENT, DEPARTMENT OF",
  "EDUCATION, DEPARTMENT OF",
  "NUCLEAR REGULATORY COMMISSION",
  "SECURITIES AND EXCHANGE COMMISSION",
  "NATIONAL SCIENCE FOUNDATION",
  "FEDERAL COMMUNICATIONS COMMISSION",
  "OFFICE OF PERSONNEL MANAGEMENT",
  "SMALL BUSINESS ADMINISTRATION",
]);

/** SAM.gov writes department names as "VETERANS AFFAIRS, DEPARTMENT OF" or "DEPT OF THE ARMY", so an
 *  official name ("Department of Veterans Affairs", "U.S. Department of the Army") matched no name and
 *  search said no notices matched (December 2026: 0 vs 2,216 for "Veterans Affairs"). Returns SAM.gov's
 *  spelling of a "Department of X" name whose spelling is known, or the plain service name for
 *  "U.S. Army" (etc.), else undefined. */
function samAgencySpelling(agency: string): string | undefined {
  let s = reverseDepartmentName(agency.trim().toUpperCase().replace(/\./g, "").replace(/\s*&\s*/g, " AND ").replace(/\s+/g, " "));
  s = s.replace(/^(?:THE )?(?:U S|US|UNITED STATES) /, "");
  if (/^(?:ARMY|NAVY|AIR FORCE|MARINE CORPS|SPACE FORCE)$/.test(s) && s !== agency.trim().toUpperCase()) return s;
  // "Department of War" is the Department of Defense's secondary name since 2025; SAM.gov still writes
  // "DEPT OF DEFENSE", so the name matched no notice.
  if (/^(?:(?:DEPARTMENT|DEPT) OF (?:THE )?WAR|WAR DEPARTMENT)$/.test(s)) return "DEPT OF DEFENSE";
  const m = /^(?:DEPARTMENT|DEPT) OF (?:THE )?(.+)$/.exec(s);
  if (!m) return undefined;
  const core = m[1];
  for (const spelling of [`${core}, DEPARTMENT OF`, `${core}, DEPARTMENT OF THE`, `DEPT OF ${core}`, `DEPT OF THE ${core}`]) {
    if (CANONICAL_DEPARTMENTS.has(spelling) || CANONICAL_SUB_TIERS.has(spelling)) return spelling;
  }
  return undefined;
}

/** SAM.gov's "X, Department of [the]" order written as "DEPARTMENT OF X" (text already upper-cased).
 *  SAM.gov writes most departments "VETERANS AFFAIRS, DEPARTMENT OF", so users write the others the same
 *  way ("Army, Department of the", "Defense, Department of"), which SAM.gov spells "DEPT OF THE ARMY". */
function reverseDepartmentName(upper: string): string {
  const m = /^(.+?),\s*(?:DEPARTMENT|DEPT\.?) OF(?: THE)?\s*$/.exec(upper.trim());
  return m ? `DEPARTMENT OF ${m[1].trim()}` : upper;
}

/** True when text is one agency in SAM.gov's "X, Department of [the]" order, so its comma is not a list. */
export function isReversedDepartmentName(text: string): boolean {
  return reverseDepartmentName(text.trim().toUpperCase()) !== text.trim().toUpperCase();
}

/** Agency text upper-cased, periods dropped, "&" written AND, single spaces. */
function normalizeAgencyText(agency: string): string {
  return agency.trim().toUpperCase().replace(/\./g, "").replace(/\s*&\s*/g, " AND ").replace(/\s+/g, " ").trim();
}

/** Leading "U.S.", "US", "United States" (after normalizeAgencyText). */
const US_PREFIX = /^(?:THE )?(?:U S|US|UNITED STATES) (?=\S)/;

/** Names users write for the Army Corps of Engineers, whose districts post as "ENDIST ..." offices. */
const USACE_ALIASES = new Set<string>(["ARMY CORPS OF ENGINEERS", "ARMY CORPS OF ENGINEERS (USACE)"]);

/** "USACE" for a written-out Corps of Engineers name, else the text unchanged. */
function agencyAliasKey(agency: string): string {
  const n = normalizeAgencyText(agency);
  const core = n.replace(US_PREFIX, "");
  if (USACE_ALIASES.has(core)) return "USACE";
  // "US EPA", "U.S. IRS": the acronym after the prefix is looked up like the bare acronym. Matched as text,
  // "EPA" is in every "DEPARTMENT" name and "IRS" in every "AFFAIRS" (December 2026: "US EPA" matched 5,746
  // active notices, none of them EPA's).
  if (core !== n && (Object.hasOwn(AGENCY_ACRONYM_MAP, core) || Object.hasOwn(OFFICE_AGENCY_PARENT_SUB_TIER, core))) return core;
  return agency;
}

/** Other ways SAM.gov may spell agency text, for text no acronym or official name covers. SAM.gov writes
 *  "US COAST GUARD", "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)" (two spaces) and
 *  "DEPT OF DEFENSE EDUCATION ACTIVITY (DODEA)", so "U.S. Coast Guard" matched only an office spelled
 *  "U.S. COAST GUARD" (December 2026: 1 of 211), and the DARPA and DoDEA names matched nothing. The first
 *  spelling is the text itself, so every notice it matched before still matches. */
function agencySpellingVariants(agency: string): string[] {
  const n = reverseDepartmentName(normalizeAgencyText(agency));
  const core = n.replace(US_PREFIX, "");
  // A word of up to 3 letters left after the prefix ("US ABC" -> "ABC") would match inside longer words, so only
  // the prefixed spellings are added for it.
  const shortCore = core !== n && /^[A-Z0-9]{1,3}$/.test(core);
  const out = [agency.trim().replace(/\s+/g, " "), n, ...(shortCore ? [] : [core])];
  const dept = /^(?:DEPARTMENT|DEPT) OF (?:THE )?(.+)$/.exec(core);
  if (dept) out.push(`DEPT OF ${dept[1]}`, `${dept[1]}, DEPARTMENT OF`);
  if (core !== n) out.push(`US ${core}`, `UNITED STATES ${core}`);
  if (n !== normalizeAgencyText(agency)) out.splice(1, 0, normalizeAgencyText(agency));
  // SAM.gov writes some names with "&" ("OFFICE OF CONSTRUCTION &  FACILITIES MGMT", "W2R2 USA ENGR R & D CTR",
  // "OCP CONSTRUCTION AND A&E DIV"); n has every "&" as AND, so add the "&" spellings too.
  for (const v of [...out]) {
    const u = v.toUpperCase();
    if (!/ AND /.test(u)) continue;
    out.push(u.replace(/ AND /g, " & "), u.replace(/\b([A-Z0-9]) AND ([A-Z0-9])\b/g, "$1&$2"));
  }
  for (const v of [...out]) if (v.includes(" (")) out.push(v.replace(/ \(/g, "  ("));
  const seen = new Set<string>();
  return out.filter(v => {
    const k = v.toUpperCase();
    if (!v || seen.has(k)) return false;
    seen.add(k);
    return true;
  });
}

/** Expands a whole-input federal agency acronym (or official department name) to its canonical SAM.gov term(s). */
export function expandAgencyTerms(agency: string): string[] {
  agency = agencyAliasKey(agency);
  const spelled = samAgencySpelling(agency);
  if (spelled) return [spelled];
  const key = agency.trim().toUpperCase();
  if (Object.hasOwn(AGENCY_ACRONYM_MAP, key)) {
    const mapped = AGENCY_ACRONYM_MAP[key];
    return Array.isArray(mapped) ? [...mapped] : [mapped as string];
  }
  const variants = agencySpellingVariants(agency);
  const exact = variants.find(v => CANONICAL_DEPARTMENTS.has(v.toUpperCase()) || CANONICAL_SUB_TIERS.has(v.toUpperCase()));
  if (exact) return [exact.toUpperCase()];
  // A spelling that contains another one adds no match (LIKE '%COAST GUARD%' already covers "US COAST GUARD").
  const upper = variants.map(v => v.toUpperCase());
  return variants.filter((_, i) => !upper.some((u, j) => j !== i && upper[i].includes(u)));
}

/** Returns the exact canonical SAM.gov department string if `agency` maps to one of the
 *  28 top-level departments (allowing an exact B-tree index seek on `department = ?`). */
export function canonicalDepartment(agency: string | undefined): string | undefined {
  if (!agency) return undefined;
  const terms = expandAgencyTerms(agency);
  if (terms.length !== 1) return undefined;
  const upper = terms[0].trim().toUpperCase();
  return CANONICAL_DEPARTMENTS.has(upper) ? upper : undefined;
}

/** Returns the exact canonical SAM.gov sub_tier string if `agency` maps to one of the
 *  23 verified 100%-parity sub-tiers (allowing an exact B-tree seek on `sub_tier = ?`). */
export function canonicalSubTier(agency: string | undefined): string | undefined {
  if (!agency) return undefined;
  const terms = expandAgencyTerms(agency);
  if (terms.length !== 1) return undefined;
  const upper = terms[0].trim().toUpperCase();
  return CANONICAL_SUB_TIERS.has(upper) ? upper : undefined;
}

/** Returns the parent SAM.gov sub_tier when an office-level agency acronym (NAVFAC, AFMC,
 *  USACE) has verified 100% containment under that sub_tier. */
export function parentSubTierForOfficeAgency(agency: string | undefined): string | undefined {
  if (!agency) return undefined;
  return OFFICE_AGENCY_PARENT_SUB_TIER[agencyAliasKey(agency).trim().toUpperCase()];
}

/** Joined abbreviations SAM.gov writes without a space, by the part users type, as GLOB patterns:
 *  "MSCHQ NORFOLK", "W7M3 USPFO ACTIVITY GAANG 165" (each state's Air National Guard), "ACC AFRC SOCONS". */
const JOINED_NAMES: Record<string, readonly string[]> = {
  ANG: ["[A-Z][A-Z]ANG"], CONS: ["SOCONS", "ECONS"], FERMI: ["FERMILAB"], GWAC: ["GWACBRANCH"], MSC: ["MSCHQ"],
  NAVSEA: ["NAVSEALOGCEN*"], NUWC: ["NAV*DIVNUWC"], PANTEX: ["PANTEXAS"], SOCOM: ["HQUSSOCOM"], USSOCOM: ["HQUSSOCOM"],
};

const asciiUpper = (t: string) => t.replace(/[a-z]/g, c => c.toUpperCase());

/** GLOB patterns that find agency text as whole words in an upper-cased name with a space on each side, so "Labor" is
 *  not in "LABORATORY" nor "Region 1" in "REGION 10". One pattern of every group must match. A plural still matches
 *  ("Forest Service" finds "FOREST SERVICES"), except "State", which is not "UNITED STATES", and so do joined
 *  abbreviations ("SOCOM" in "USSOCOM", "NAVAIR" in "NAVAIRSYSCOM"). */
function wholeWordGlobs(text: string): string[][] {
  const upper = asciiUpper(text);
  const lit = (t: string) => t.replace(/[*?[]/g, "[$&]");
  const last = /[A-Z0-9]*$/.exec(upper)![0];
  const left = /^[A-Z]/.test(upper) ? "[^A-Z]" : /^[0-9]/.test(upper) ? "[^0-9]" : "";
  // The end of an office code may be left off ("FA82" for FA8200); a plain number is whole.
  const right = /[A-Z]$/.test(last) ? "[^A-Z]" : /^[0-9]+$/.test(last) ? "[^0-9]" : "";
  const ends = [right];
  if (/[A-Z]{3}$/.test(last) && !last.endsWith("S") && last !== "STATE") ends.push("S[^A-Z]");
  // "Great Plains Region" posts as "GREAT PLAINS REGIONAL OFFICE" too.
  if (last === "REGION") ends.push("AL[^A-Z]");
  // A shortened word still finds the full one: "National Oceanic and Atmospheric Admin", "Naval Research Lab".
  ends.push(...abbreviatedWords(last).map(full => full.slice(last.length)));
  const word = /^[A-Z]{3,}$/.test(upper);
  // Air Force buying offices add letters to a shared start: PZIM, PZIMA, PZIMB.
  if (/^PZ[A-Z]*$/.test(last)) ends.splice(0, ends.length, "");
  if (word) ends.push("SYS");
  const whole = ends.map(end => `*${left}${lit(upper)}${end}*`);
  if (word) whole.push(`*[^A-Z]US${upper}[^A-Z]*`);
  if (Object.hasOwn(JOINED_NAMES, upper)) whole.push(...JOINED_NAMES[upper].map(g => `*[^A-Z]${g}[^A-Z]*`));
  const fits = (g: string) => new TextEncoder().encode(g).length <= 50;
  if (whole.every(fits)) return [whole];
  // D1 refuses patterns over 50 bytes. The whole text is matched beside this, so for long text only its ends are.
  const chars = Array.from(upper);
  let n = chars.length;
  const groups = () => [[`*${left}${lit(chars.slice(0, n).join(""))}*`], ends.map(end => `*${lit(chars.slice(-n).join(""))}${end}*`)];
  while (!groups().flat().every(fits)) n--;
  return groups();
}

/** A GLOB pattern of wholeWordGlobs as a regular expression. */
function globRegExp(glob: string): RegExp {
  const source = glob.replace(/\[(\^?)([^\]]+)\]|[\s\S]/g, (c, not: string | undefined, set: string | undefined) =>
    set !== undefined ? `[${not}${set.replace("[", "\\[")}]` : c === "*" ? "[^]*" : c.replace(/[.+^$(){}|\\/\]]/, "\\$&"));
  return new RegExp(`^${source}$`);
}

/** Text of USACE, NAVFAC and AFMC, whose names were checked one by one, is matched anywhere in a name. */
function matchedAnywhere(agency: string): boolean {
  return Boolean(parentSubTierForOfficeAgency(agency)) || agencyAliasKey(agency).trim().toUpperCase() === "USACE";
}

/** USPS state, D.C., territory and military codes. */
const US_STATE_CODES = new Set<string>([
  "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
  "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR",
  "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR", "GU", "VI", "AS", "MP", "FM",
  "MH", "PW", "AA", "AE", "AP",
]);

/** "NAVSUP FLC Norfolk, VA" as the office text and its state, else undefined. */
function officeWithState(agency: string): {office: string; state: string} | undefined {
  const m = /^(.*\S)\s*,\s*([A-Za-z]{2})$/.exec(agency.trim());
  if (!m || !US_STATE_CODES.has(m[2].toUpperCase())) return undefined;
  return {office: m[1].trim(), state: m[2].toUpperCase()};
}

/** For a search that found nothing: a note naming the closest current SAM.gov names for each agency text in
 *  `terms` that matches no current department, sub-tier or office name, so the answer is never a bare zero
 *  (December 2026: "NAVSUP FLC Norfolk" found 0; SAM.gov writes "NAVSUP FLT LOG CTR NORFOLK", 126 notices).
 *  Agency text that does match a current name (the zero comes from other filters) gets no note. Reads the
 *  per-load name list (agency-suggest.ts), never the notices. */
export async function agencyMissNote(db: Database, terms: string[]): Promise<{note: string; suggestions: string[]} | undefined> {
  const texts = terms.map(t => t.trim()).filter(Boolean);
  if (!texts.length) return undefined;
  let names;
  try {
    names = await currentAgencyNames(db);
  } catch {
    return undefined;
  }
  if (!names.length) return undefined;
  const plainNames = names.map(n => n.name);
  const notes: string[] = [];
  const suggestions: string[] = [];
  for (const text of texts) {
    const located = officeWithState(text);
    if (agencyTextInNames(text, plainNames)) continue;
    const close = closestAgencyNames(located ? located.office : text, names);
    notes.push(agencySuggestionNote(text, close));
    suggestions.push(...close.filter(c => !suggestions.includes(c)));
  }
  return notes.length ? {note: notes.join(" "), suggestions} : undefined;
}

/** True when agency text (or, for "OFFICE, ST", its office part) is in one of the names, read the way
 *  agencyPredicate matches. */
function agencyTextInNames(text: string, names: string[]): boolean {
  const located = officeWithState(text);
  return [text, ...(located ? [located.office] : [])].some(t => names.some(agencyNameTest(t)));
}

/** True only when every agency text is canonical-free and in no current name and (for each archive shard given) no
 *  archived latest-version name, all lists read successfully. Then a search for it matches no notice, so it can be
 *  answered without scanning. Any list that cannot be read answers false (search as before). */
export async function agencyKnownNowhere(db: Database, terms: string[], historyDbs: Database[]): Promise<boolean> {
  const texts = terms.map(t => t.trim()).filter(Boolean);
  if (!texts.length) return false;
  if (texts.some(t => canonicalDepartment(t) || canonicalSubTier(t) || parentSubTierForOfficeAgency(t))) return false;
  const missesAll = (names: NameCount[]) => {
    const plain = names.map(n => n.name);
    return texts.every(t => !agencyTextInNames(t, plain));
  };
  try {
    // The current list is cheap and settles most text; the archive's list is read only for text it does not have.
    const current = await currentAgencyNames(db);
    if (!current.length || !missesAll(current)) return false;
    for (const [i, h] of historyDbs.entries()) {
      if (!missesAll(await archivedAgencyNames(h, i))) return false;
    }
    return true;
  } catch {
    return false;
  }
}

/** Most exact names one archive agency predicate may list; broader text is matched with LIKE as before. */
const MAX_EXACT_AGENCY_NAMES = 200;

/** Whether agencyNamePredicate's clauses for `agency` match a name: the same spellings, whole words, ASCII case only,
 *  and runs of spaces read as one the same way. */
function agencyNameTest(agency: string): (name: string | null) => boolean {
  const anywhere = matchedAnywhere(agency);
  const terms = expandAgencyTerms(agency).map(term => {
    const spaced = /\s/.test(term.trim());
    const text = asciiUpper(spaced ? term.trim().replace(/\s+/g, " ") : term);
    return {spaced, text, words: anywhere ? [] : wholeWordGlobs(text).map(group => group.map(globRegExp))};
  });
  return name => {
    if (name === null) return false;
    const raw = asciiUpper(name);
    const single = raw.replaceAll("  ", " ").replaceAll("  ", " ");
    return terms.some(t => {
      const read = t.spaced ? single : raw;
      return read.includes(t.text) && t.words.every(group => group.some(re => re.test(` ${read} `)));
    });
  };
}

/** An archive agency predicate and the covering index it seeks. */
export interface ExactAgency {sql: string; params: unknown[]; index: "arch_dept_posted" | "arch_subtier_posted"}

/** The same rows as agencyPredicate over latest-version archived notices, written as exact names so SQLite seeks
 *  arch_dept_posted or arch_subtier_posted. The LIKE form reads all 2.2 million archived notices (about half a
 *  second of one core for each search); on December 27, 2026 one caller working down a list of agencies filled the
 *  archive's lane with them and 95 searches ran past the 10-second limit. Undefined (use agencyPredicate) for text
 *  that already seeks an index and text that matches too many names. */
export function exactArchivedAgency(agency: string, triples: AgencyTriple[]): ExactAgency | undefined {
  const located = officeWithState(agency);
  const texts = located?.office ? [agency, located.office] : [agency];
  if (texts.some(t => canonicalDepartment(t) || canonicalSubTier(t) || parentSubTierForOfficeAgency(t)
    || agencyAliasKey(t).trim().toUpperCase() === "USACE")) return undefined;
  const inList = (column: string, names: Set<unknown>) => `${column} IN (${[...names].map(() => "?").join(", ")})`;
  const params: unknown[] = [];
  const parts: string[] = [];
  const matched = new Set<AgencyTriple>();
  for (const [i, text] of texts.entries()) {
    const test = agencyNameTest(text);
    const names: [string, number, Set<string>][] = [["o.department", 0, new Set()], ["o.sub_tier", 1, new Set()], ["o.office", 2, new Set()]];
    for (const triple of triples) {
      for (const [, n, set] of names) {
        if (!test(triple[n])) continue;
        set.add(triple[n] as string);
        matched.add(triple);
      }
    }
    const used = names.filter(([, , set]) => set.size);
    if (!used.length) continue;
    const any = `(${used.map(([column, , set]) => inList(column, set)).join(" OR ")})`;
    params.push(...used.flatMap(([, , set]) => [...set]));
    if (i === 0) parts.push(any);
    else {
      parts.push(`(${any} AND o.office_state = ?)`);
      params.push(located!.state);
    }
  }
  if (!parts.length) return {sql: "1 = 0", params: [], index: "arch_subtier_posted"};
  const seeks = ([["arch_dept_posted", "o.department", 0], ["arch_subtier_posted", "o.sub_tier", 1]] as const)
    .map(([index, column, n]) => ({index, column, n, names: new Set([...matched].map(t => t[n]))}))
    .filter(s => !s.names.has(null) && s.names.size <= MAX_EXACT_AGENCY_NAMES);
  // Every notice of those departments (or sub-tiers) matches: the seek alone is the answer.
  if (parts.length === 1 && !located) {
    for (const s of seeks) {
      if (triples.every(t => !s.names.has(t[s.n]) || matched.has(t))) return {sql: inList(s.column, s.names), params: [...s.names], index: s.index};
    }
  }
  const narrow = seeks.at(-1); // by sub-tier unless a matching notice has none
  if (!narrow || narrow.names.size + params.length > MAX_EXACT_AGENCY_NAMES) return undefined;
  return {sql: `(${inList(narrow.column, narrow.names)} AND (${parts.join(" OR ")}))`, params: [...narrow.names, ...params], index: narrow.index};
}

/** Most agencies one comma list may name in the Explorer and in alerts. */
export const MAX_AGENCY_LIST = 5;

/** The comma-separated parts of agency text, trimmed, blanks and repeats dropped. */
export function splitAgencyList(agency: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  // A 2-letter U.S. state code after a comma is where the office before it is ("NAVSUP FLC Norfolk, VA"),
  // never an agency of its own ("VA" would be Veterans Affairs).
  const pieces: string[] = [];
  for (const raw of agency.split(",")) {
    const piece = raw.trim();
    if (pieces.length && US_STATE_CODES.has(piece.toUpperCase()) && pieces[pieces.length - 1]) pieces[pieces.length - 1] += `, ${piece}`;
    else pieces.push(piece);
  }
  for (const raw of pieces) {
    const part = raw.trim();
    const key = part.toUpperCase();
    if (part && !seen.has(key)) {
      seen.add(key);
      out.push(part);
    }
  }
  return out;
}

/** The agencies agency text names. A comma separates agencies ("Army, Navy" is Army or
 *  Navy), except when the whole text is itself a name SAM.gov uses: "VETERANS AFFAIRS,
 *  DEPARTMENT OF" and "DLA AVIATION AT OGDEN, UT" stay one agency. That is checked
 *  against current notices; if the check fails the text is kept whole, as before lists. */
export async function resolveAgencyTerms(db: Database, agency: string | undefined): Promise<string[]> {
  const text = agency?.trim();
  if (!text) return [];
  if (!text.includes(",")) return [text];
  // "Army, Department of the" is one agency in SAM.gov's order, not "Army" or "Department of the".
  if (isReversedDepartmentName(text)) return [text];
  const parts = splitAgencyList(text);
  if (parts.length < 2) return parts.length ? parts : [text];
  try {
    const whole = agencyPredicate(text, ["o.department", "o.sub_tier", "o.office"]);
    const res = await db.prepare(`SELECT 1 AS hit FROM opportunities o WHERE o.is_latest = 1 AND ${whole.sql} LIMIT 1`)
      .bind(...whole.params).all<{hit: number}>();
    if (res.results.length) return [text];
  } catch {
    return [text];
  }
  if (parts.length > MAX_AGENCY_LIST) throw new ToolError(`List at most ${MAX_AGENCY_LIST} agencies, separated by commas.`);
  return parts;
}

/** agencyPredicate for one agency, or any of several (OR). */
export function agencyListPredicate(
  terms: string[],
  columns: string[] = ["o.department", "o.sub_tier", "o.office"],
  opts?: {escapeWildcards?: boolean; fewParams?: boolean},
): {sql: string; params: unknown[]} {
  if (terms.length === 1) return agencyPredicate(terms[0], columns, opts);
  const parts = terms.map(term => agencyPredicate(term, columns, {...opts, fewParams: true}));
  return {sql: `(${parts.map(p => `(${p.sql})`).join(" OR ")})`, params: parts.flatMap(p => p.params)};
}

/** Builds a case-insensitive predicate for agency/department columns.
 *  Canonical departments use `department = ?`, canonical sub-tiers use `sub_tier = ?`,
 *  and contained office-level agencies (NAVFAC, AFMC, USACE) add `sub_tier = ? AND (office LIKE ...)`
 *  so SQLite seeks covering department/sub_tier indexes instead of scanning all 1.67M archive rows. */
export function agencyPredicate(
  agency: string,
  columns: string[] = ["o.department", "o.sub_tier", "o.office"],
  opts?: {escapeWildcards?: boolean; fewParams?: boolean},
): {sql: string; params: unknown[]} {
  // "NAVSUP FLC Norfolk, VA": SAM.gov's own "OFFICE, ST" spelling, or the office text with a contracting office in
  // that state (December 2026: the Explorer read "VA" as Veterans Affairs and answered with all 2,216 VA notices).
  const located = officeWithState(agency);
  if (located && located.office.length > 0) {
    const whole = agencyNamePredicate(agency, columns, opts);
    const part = agencyNamePredicate(located.office, columns, opts);
    const officeCol = columns.find(c => c === "office" || c.endsWith(".office"));
    // The changes table has no office_state; there the office text alone is matched.
    const stateCol = officeCol?.startsWith("o.") ? "o.office_state" : undefined;
    return stateCol
      ? {sql: `(${whole.sql} OR (${part.sql} AND ${stateCol} = ?))`, params: [...whole.params, ...part.params, located.state]}
      : {sql: `(${whole.sql} OR ${part.sql})`, params: [...whole.params, ...part.params]};
  }
  return agencyNamePredicate(agency, columns, opts);
}

/** agencyPredicate for agency text read as one name. */
function agencyNamePredicate(
  agency: string,
  columns: string[],
  opts?: {escapeWildcards?: boolean; fewParams?: boolean},
): {sql: string; params: unknown[]} {
  const canon = canonicalDepartment(agency);
  const deptCol = columns.find(c => c === "department" || c.endsWith(".department"));
  if (canon && deptCol) {
    return {sql: `${deptCol} = ?`, params: [canon]};
  }
  const canonSub = canonicalSubTier(agency);
  const subTierCol = columns.find(c => c === "sub_tier" || c.endsWith(".sub_tier"));
  if (canonSub && subTierCol) {
    return {sql: `${subTierCol} = ?`, params: [canonSub]};
  }
  const parentSub = parentSubTierForOfficeAgency(agency);
  const officeCol = columns.find(c => c === "office" || c.endsWith(".office"));
  const effectiveCols = (parentSub && subTierCol && officeCol)
    ? [officeCol]
    : (agencyAliasKey(agency).trim().toUpperCase() === "USACE"
        ? (() => {
            const nonDept = columns.filter(c => c !== "department" && !c.endsWith(".department"));
            if (!nonDept.length) return columns;
            return [...nonDept].sort((a, b) => Number(b.endsWith("office")) - Number(a.endsWith("office")));
          })()
        : columns);
  const terms = expandAgencyTerms(agency);
  const clauses: string[] = [];
  const params: unknown[] = [];
  const anywhere = matchedAnywhere(agency);
  // Every name on one line each. A list of agencies, or text with many spellings, is matched on it with one parameter
  // in place of three (slower), to stay within D1's 100.
  const together = !anywhere && terms.length > (opts?.fewParams ? 1 : 4);
  const joined = `(' ' || ${effectiveCols.map(c => `coalesce(${c}, '')`).join(" || ' ' || char(10) || ' ' || ")} || ' ')`;
  for (const term of terms) {
    // Always match % and _ literally (escaped), so alerts, MCP tools, Explorer search and
    // Explorer changes give the same rows for the same agency text. opts.escapeWildcards is
    // kept for call-site compatibility; stripping them silently changed the match.
    void opts;
    // SAM.gov names often carry doubled spaces ("DLA  AVIATION AT OGDEN, UT": 195 offices, ~2,000 active
    // notices in December 2026), so "DLA Aviation at Ogden" matched none of its 468 notices. Text with spaces
    // is matched with runs of spaces read as one; replace() runs only on names that have a doubled space.
    const spaced = /\s/.test(term.trim());
    const text = spaced ? term.trim().replace(/\s+/g, " ") : term;
    const col = (c: string) => spaced ? `(CASE WHEN instr(${c}, '  ') > 0 THEN replace(replace(${c}, '  ', ' '), '  ', ' ') ELSE ${c} END)` : c;
    const names = spaced ? `replace(replace(${joined}, '  ', ' '), '  ', ' ')` : joined;
    const escaped = text.replace(/[\\%_]/g, c => `\\${c}`);
    const like = `%${escaped}%`;
    const short = new TextEncoder().encode(like).length <= 50;
    const found: string[] = [];
    for (const c of together ? [names] : effectiveCols.map(col)) {
      found.push(short ? `${c} LIKE ? ESCAPE '\\'` : `instr(lower(${c}), ?) > 0`);
      params.push(short ? like : text.toLowerCase());
    }
    if (anywhere) {
      clauses.push(...found);
      continue;
    }
    // Then the word ends, looked at only in names that have the text.
    const words = wholeWordGlobs(text);
    const ends = words.map(group => `(${group.map(() => `upper(${names}) GLOB ?`).join(" OR ")})`).join(" AND ");
    // Most names have the text between spaces in capitals (or its last word in full), which is quicker to see.
    const last = /[A-Z]*$/.exec(asciiUpper(text))![0];
    const [full] = abbreviatedWords(last);
    const plain = `* ${asciiUpper(text).replace(/[*?[]/g, "[$&]")}${full ? full.slice(last.length) : " "}*`;
    const quick = new TextEncoder().encode(plain).length <= 50;
    clauses.push(`((${found.join(" OR ")}) AND ${quick ? `(${joined} GLOB ? OR ${ends})` : ends})`);
    params.push(...(quick ? [plain] : []), ...words.flat());
  }
  if (parentSub && subTierCol && officeCol) {
    return {sql: `(${subTierCol} = ? AND (${clauses.join(" OR ")}))`, params: [parentSub, ...params]};
  }
  return {sql: `(${clauses.join(" OR ")})`, params};
}

/** A uniform DoD/agency PIID written without dashes: 6-character office code, 2-digit year, 1-2 type letters, 4 characters. */
const UNDASHED_PIID = /^([A-Z0-9]{6})(\d{2})([A-Z]{1,2})([A-Z0-9]{4})$/i;

/** The spellings of a solicitation number to match: as written, without its dashes, and a PIID-shaped number with
 *  the dashes SAM.gov often shows ("N0024427Q0019" -> "N00244-27-Q-0019", "FA810525SS0007" -> "FA8105-25-SS-0007"). SAM.gov files a solicitation under one
 *  spelling, so "N0024427Q0019" found nothing filed as "N00244-27-Q-0019". A number with no dashes and no PIID
 *  shape has the one spelling. */
export function solicitationNumberForms(sol: string): string[] {
  const s = sol.trim();
  const forms = [s];
  const undashed = s.includes("-") ? s.replace(/-/g, "") : s;
  if (/^[A-Za-z0-9]+$/.test(undashed)) {
    forms.push(undashed);
    const m = UNDASHED_PIID.exec(undashed);
    if (m) forms.push(`${m[1]}-${m[2]}-${m[3]}-${m[4]}`);
  }
  const seen = new Set<string>();
  return forms.filter(f => f && !seen.has(f.toUpperCase()) && Boolean(seen.add(f.toUpperCase())));
}

/** SQL matching `column` against `count` spellings (case-insensitive); one spelling keeps the plain `= ?` form. */
export function solicitationMatchSql(column: string, count: number): string {
  const one = `${column} = ? COLLATE NOCASE`;
  return count <= 1 ? one : `(${Array.from({length: count}, () => one).join(" OR ")})`;
}

/** Endings some offices, most of all the VA, add to the number of a notice when they post its next stage or post it again. */
const NUMBER_ENDINGS = [..."12345"].map(digit => `_${digit}`).concat([..."123"].flatMap(digit => [`_0${digit}`, `_00${digit}`, `_000${digit}`]));
/** The spellings of a solicitation number, and for one typed without such an ending, those with it. */
function numbersToSearch(typed: string): string[] {
  const forms = solicitationNumberForms(typed), plain = typed.replace(/-/g, "");
  return /^(?=.*\d)[A-Za-z0-9]{8,}$/.test(plain) ? [...forms, ...NUMBER_ENDINGS.map(ending => plain + ending)] : forms;
}

/** How get_opportunity reads a solicitation number. */
interface NumberAsked {
  typed: string;
  /** Every number to look up. */
  match: string[];
  /** Those of them that are not what was asked for when a notice has the number as typed. */
  others: string[];
  /** The number was typed with an ending such as _1: only a notice with that very number is the answer. */
  exact: boolean;
  /** Whether `match` counts endings such as _1, by the rule search_attachments has. */
  endings: boolean;
}
function numberAsked(typed: string): NumberAsked {
  const ending = NUMBER_ENDINGS.find(ending => typed.endsWith(ending)) ?? "";
  const plain = typed.slice(0, typed.length - ending.length), shared = numbersToSearch(plain);
  const forms = solicitationNumberForms(typed);
  if (shared.length === solicitationNumberForms(plain).length) return {typed, match: forms, others: forms.slice(1), exact: false, endings: false};
  const rest = shared.filter(number => !sameNumber(number, typed));
  return {typed, match: [typed, ...rest], others: ending ? rest : forms.slice(1), exact: ending !== "", endings: true};
}
const sameNumber = (a: unknown, b: unknown): boolean => String(a ?? "").toUpperCase() === String(b ?? "").toUpperCase();
const isOther = (asked: NumberAsked, row: Row): boolean => asked.others.some(number => sameNumber(number, row.solicitation_number));

/** Says which other notices share the number, when an ending such as _1 is what tells some of them apart. `siblings` are the
 *  notices found with it, earlier versions among them, which are not counted; `cut` when there are more than those. */
function sharedNumberNote(asked: NumberAsked | undefined, row: Row, siblings: Row[], isArchived: boolean, cut: boolean): string[] {
  if (!asked?.endings) return [];
  const others = [...new Map(siblings.filter(r => r.is_latest === 1 && r.notice_id !== row.notice_id).map(r => [r.notice_id, r])).values()]
    .sort((a, b) => String(b.posted_at ?? "").localeCompare(String(a.posted_at ?? "")));
  if (!others.some(r => !sameNumber(r.solicitation_number, row.solicitation_number))) return [];
  if (![row, ...others].some(r => NUMBER_ENDINGS.some(ending => String(r.solicitation_number ?? "").endsWith(ending)))) return [];
  const passedOver = new Set(others.filter(r => String(r.posted_at ?? "") > String(row.posted_at ?? "")).map(r =>
    r.archived_on && !isArchived ? "archived notices" : NO_RESPONSE_TYPES.includes(r.notice_type) && !NO_RESPONSE_TYPES.includes(row.notice_type) ? "award notices and justifications" : ""));
  const which = asked.exact || passedOver.has("") ? (sameNumber(row.solicitation_number, asked.typed) ? "; this one has the number as typed" : "")
    : `; this is the newest${passedOver.size ? `, not counting ${[...passedOver].sort().reverse().join(" or ")}` : ""}`;
  const named = others.map(r => `${r.solicitation_number} (${r.notice_type}, posted ${String(r.posted_at ?? r.posted_date).slice(0, 10)}${r.archived_on ? ", archived" : ""}, notice_id ${r.notice_id})`);
  return [`${cut && others.length >= 20 ? "At least " : ""}${others.length + 1} notices share this solicitation number, counting those with an ending such as _1${which}. `
    + (others.length === 1 ? `The other is ${named[0]}. Pass its notice_id to open it.` : `The others are ${someOf(named)}. Pass a notice_id to open one.`)];
}

/** How recent a notice, and how near its deadline a year later, for a deadline before the posted date to be read as a mistyped year. */
const MISTYPED_YEAR_DAYS = 60;

const utcSeconds = (d: Date) => d.toISOString().slice(0, 19) + "Z";

/** The earliest moment that, with one year added, is not before `now`: the same date and time a year earlier.
 *  On February 29 that date does not exist, so it is the start of March 1 (February 28 a year on is already past). */
export function oneYearBefore(now: Date): Date {
  const d = new Date(now);
  d.setUTCFullYear(d.getUTCFullYear() - 1);
  if (d.getUTCDate() !== now.getUTCDate()) d.setUTCHours(0, 0, 0, 0);
  return d;
}

export function buildQuery(args: Args, now: Date, opts: QueryOptions = {}): Query {
  const table = opts.archivedTable ? "archived_opportunities" : "opportunities";
  const ftsTable = opts.archivedTable ? "archived_opportunities_fts" : "opportunities_fts";
  const q: Query = {from: `${table} o`, where: [], params: [], fts: false, notes: []};
  const keywords = str(args, "keywords");
  if (keywords !== undefined) {
    const {match, droppedOperators, strippedTokens, exclusionNotes} = parseFtsQuery(keywords);
    if (!match) throw new ToolError("keywords has no searchable words.");
    q.from = `${ftsTable} JOIN ${table} o ON o.rowid = ${ftsTable}.rowid`;
    q.where.push(`${ftsTable} MATCH ?`);
    q.params.push(match);
    q.fts = true;
    if (droppedOperators.length) {
      q.notes.push(`Boolean operator${droppedOperators.length > 1 ? "s" : ""} (${droppedOperators.join(", ")}) ${droppedOperators.length > 1 ? "are" : "is"} not supported in keyword search and ${droppedOperators.length > 1 ? "were" : "was"} ignored; all remaining words are matched with AND.`);
    }
    if (strippedTokens.length) {
      q.notes.push(`Special characters were stripped from keyword token${strippedTokens.length > 1 ? "s" : ""} (${strippedTokens.join(", ")}), which may broaden matches.`);
    }
    q.notes.push(...exclusionNotes);
  }
  const types = list(args, "notice_types", /./, "a SAM.gov notice type", NOTICE_TYPES);
  if (keywords !== undefined && types.some(t => NO_RESPONSE_TYPES.includes(t))) q.notes.push(KEYWORD_AWARDEE_NOTE);
  if (types.length) {
    q.where.push(`o.notice_type IN (${types.map(() => "?").join(", ")})`);
    q.params.push(...types);
  }
  if (types.includes("Justification and Approval (J&A)") && !types.includes("Justification")) q.notes.push(LEGACY_JA_NOTE);
  if (types.includes("Justification") && !types.includes("Justification and Approval (J&A)")) q.notes.push(JUSTIFICATION_JA_NOTE);
  if (types.includes("Modification/Amendment/Cancel")) q.notes.push(LEGACY_MOD_NOTE);
  const prefixes = (key: string, column: string, pattern: RegExp, hint: string, exactLen: number) => {
    const codes = list(args, key, pattern, hint);
    if (!codes.length) return;
    const clauses: string[] = [];
    for (const raw of codes) {
      const c = raw.toUpperCase();
      if (c.length >= exactLen) {
        clauses.push(`o.${column} = ?`);
        q.params.push(c);
      } else {
        const upper = c.slice(0, -1) + String.fromCharCode(c.charCodeAt(c.length - 1) + 1);
        clauses.push(`(o.${column} >= ? AND o.${column} < ?)`);
        q.params.push(c, upper);
      }
    }
    q.where.push(`(${clauses.join(" OR ")})`);
  };
  prefixes("naics_codes", "naics_code", /^\d{2,6}$/, "a 2- to 6-digit NAICS code", 6);
  prefixes("psc_codes", "psc_code", /^[A-Z0-9]{1,4}$/i, "a PSC code or prefix of up to 4 characters", 4);
  const setAsides = list(args, "set_aside_codes", /./, "a SAM.gov set-aside code", SET_ASIDE_CODES);
  if (setAsides.length) {
    q.where.push(`o.set_aside_code IN (${setAsides.map(() => "?").join(", ")})`);
    q.params.push(...setAsides);
  }
  if (setAsides.includes("NONE")) q.notes.push(SET_ASIDE_NONE_NOTE);
  const agency = str(args, "agency", 200);
  const isCanonAgency = Boolean(canonicalDepartment(agency) || canonicalSubTier(agency) || parentSubTierForOfficeAgency(agency));
  if (agency !== undefined && isCanonAgency) {
    const ap = agencyPredicate(agency, undefined, {escapeWildcards: true});
    q.where.push(ap.sql);
    q.params.push(...ap.params);
  }
  for (const [key, column] of [["place_of_performance_state", "pop_state"], ["office_state", "office_state"]]) {
    const state = str(args, key, 2);
    if (state === undefined) continue;
    if (!/^[A-Za-z]{2}$/.test(state)) throw new ToolError(`${key} must be a two-letter code.`);
    q.where.push(`o.${column} = ?`);
    q.params.push(state.toUpperCase());
  }
  const sol = str(args, "solicitation_number", 100);
  if (sol !== undefined) {
    const forms = solicitationNumberForms(sol);
    q.where.push(solicitationMatchSql("o.solicitation_number", forms.length));
    q.params.push(...forms);
  }
  const ranges: [string, string, string][] = [
    ["posted_from", "o.posted_date >= ?", ""], ["posted_to", "o.posted_date <= ?", ""],
    ["deadline_from", "substr(o.response_deadline, 1, 10) >= ?", ""], ["deadline_to", "substr(o.response_deadline, 1, 10) <= ?", ""],
  ];
  for (const [key, clause] of ranges) {
    const value = date(args, key);
    if (value !== undefined) {
      q.where.push(clause);
      q.params.push(value);
    }
  }
  for (const [from, to] of [["posted_from", "posted_to"], ["deadline_from", "deadline_to"]]) {
    const lower = date(args, from), upper = date(args, to);
    if (lower && upper && lower > upper) throw new ToolError(`${from} must be on or before ${to}.`);
  }
  if (!opts.archivedTable && !opts.includeArchivedMode) {
    // SAM.gov archives a notice early on its archive date (US Eastern), but that day's file still lists it
    // as active until the next file moves it to the archive (December 2026: SPMYM4-27-Q-0866, archive date
    // 2026-12-21, archived on SAM.gov at 01:07 Eastern, still served all day as an open solicitation).
    const cut = notArchivedOnSamClause(now);
    q.archiveCut = {where: q.where.length, param: q.params.length};
    q.where.push(cut.sql);
    q.params.push(...cut.params);
  }
  if (!bool(args, "include_earlier_versions")) {
    q.where.push("o.is_latest = 1");
  }
  if (agency !== undefined && !isCanonAgency) {
    if ((args as {[AGENCY_NOWHERE]?: boolean})[AGENCY_NOWHERE]) {
      // The text is in no current or archived agency name (withAgencyShortCut): nothing to scan for.
      q.where.push("1 = 0");
    } else {
      const ap = (opts.archivedTable ? archivedAgencyOf(args) : undefined) ?? agencyPredicate(agency, undefined, {escapeWildcards: true});
      q.where.push(ap.sql);
      q.params.push(...ap.params);
    }
  }
  if (!opts.archivedTable && !opts.includeArchivedMode && !bool(args, "include_past_deadlines")) {
    // Award notices and justifications take no responses; a deadline on them
    // (e.g. GSA's placeholder on schedule awards) is not one to filter on.
    // Undated non-award notices posted over a year ago are stale SAM.gov
    // records left active without an archive date; treat them as expired.
    const undatedCutoff = new Date(now.getTime() - 365 * 86_400_000).toISOString().slice(0, 10);
    // A deadline before the posting date is a past deadline like any other: usually a cancellation or update
    // posted after closing. But on some open notices the year is typed one too early, so a newly posted one is kept
    // if its deadline a year later is ahead and near. Ahead alone is not enough: that is true of any notice posted
    // soon after it closed. The limits are worked out here, so no row needs date math, and written into the
    // statement, as the sort does with the time now, to leave D1's 100 parameters to the filters.
    // deadline_to never matches an undated notice and is for real deadlines, so both parts are left out with it.
    const dueBy = date(args, "deadline_to") !== undefined;
    const yearAgo = oneYearBefore(now), near = MISTYPED_YEAR_DAYS * 86_400_000;
    const mistypedYear = `(o.response_deadline_utc >= '${utcSeconds(yearAgo)}' AND o.response_deadline_utc <= '${utcSeconds(new Date(yearAgo.getTime() + near))}' AND o.posted_date >= '${new Date(now.getTime() - near).toISOString().slice(0, 10)}' AND substr(o.response_deadline_utc, 1, 10) < o.posted_date)`;
    q.where.push(
      `(o.notice_type IN (${NO_RESPONSE_TYPES.map(() => "?").join(", ")}) OR o.response_deadline_utc >= ?${dueBy ? "" : ` OR (o.response_deadline_utc IS NULL AND o.posted_date >= ?) OR ${mistypedYear}`})`,
    );
    q.params.push(...NO_RESPONSE_TYPES, utcSeconds(now), ...(dueBy ? [] : [undatedCutoff]));
    q.notes.push(dueBy
      ? "Notices whose response deadline has passed are excluded (award notices and justifications are kept). Set include_past_deadlines to true to include them."
      : `Notices whose response deadline has passed and undated notices posted over a year ago are excluded (award notices and justifications are kept). A notice posted in the past ${MISTYPED_YEAR_DAYS} days whose deadline is before its posted date is kept if that deadline would fall in the next ${MISTYPED_YEAR_DAYS} days a year later, since the year is likely mistyped. Set include_past_deadlines to true to include them.`);
  }
  return q;
}

/** The active-only count and, in the same pass, how many otherwise matching notices the archive-day rule hides
 *  (archive_day): the rule moves from the WHERE clause into the counted columns. `hidden` is its opposite. */
function countWithArchiveDay(q: Query, now: Date): {where: string; params: unknown[]; hidden: string; n: string} {
  if (!q.archiveCut) return {where: whereSql(q), params: q.params, hidden: "0", n: "COUNT(*) AS n"};
  const {where, param} = q.archiveCut;
  const hidden = `o.archive_date <= '${easternDate(now)}'`;
  const day = `COUNT(CASE WHEN ${hidden} THEN 1 END)`;
  return {
    where: whereSql({...q, where: q.where.filter((_, i) => i !== where)}),
    params: q.params.filter((_, i) => i !== param),
    hidden, n: `COUNT(*) - ${day} AS n, ${day} AS archive_day`,
  };
}

function archiveDayNote(n: number): string | undefined {
  if (!n) return undefined;
  return `${n} more matching ${n === 1 ? "notice is" : "notices are"} left out because ${n === 1 ? "its archive date has" : "their archive dates have"} come (award notices and justifications too): SAM.gov archives a notice early on that date. Set include_archived to true to see ${n === 1 ? "it" : "them"}, along with notices archived earlier.`;
}

const whereSql = (q: Query) => (q.where.length ? " WHERE " + q.where.join(" AND ") : "");

// Single-column indexes on the active table, most selective filter first. D1 bills
// every index entry a query visits, so a filtered count or search that scans the
// covering opp_facets/opp_rid_facets index reads all ~46-66K notices even when a
// few hundred match. Seeking the filter's own index reads only the matching entries
// (plus a row lookup each); the WHERE clause, and so the answer, is unchanged.
const ACTIVE_FILTER_INDEXES: readonly [string, string][] = [
  ["naics_code", "opp_naics"],
  ["psc_code", "opp_psc"],
  ["department", "opp_department"],
  ["sub_tier", "opp_sub_tier"],
  ["office_state", "opp_office_state"],
  ["pop_state", "opp_pop_state"],
  ["set_aside_code", "opp_set_aside"],
  // (is_latest, posted_date, ...): a posted-date range over latest versions only.
  ["posted_date", "opp_latest_posted"],
];
// Columns whose index can be slower than the covering scan when a notice type
// filter already narrows opp_facets (is_latest, notice_type, ...).
const BROAD_FILTER_COLUMNS = new Set(["set_aside_code", "posted_date"]);
// The department that holds most active notices: its index entries outnumber the
// covering scan, so it stays on opp_facets.
const BROAD_DEPARTMENTS = new Set(["DEPT OF DEFENSE"]);

/** The one column a top-level WHERE clause constrains in an index-seekable way
 *  (=, IN, range, OR of those), or null. `(o.sub_tier = ? AND (...))` counts as sub_tier. */
function seekableColumn(clause: string): string | null {
  if (clause.startsWith("(o.sub_tier = ? AND (")) return "sub_tier";
  const cols = new Set(Array.from(clause.matchAll(/\bo\.(\w+)/g), m => m[1]));
  if (cols.size !== 1) return null;
  const rest = clause
    .replace(/\bo\.\w+/g, "")
    .replace(/\bIN \((?:\?, )*\?\)/g, "")
    .replace(/>=|<=|<|=|\?|\bOR\b|\bAND\b|[()\s]/g, "");
  return rest === "" ? [...cols][0] : null;
}

/** For a query on the active `opportunities` table that keeps latest versions only:
 *  the single-column index to seek, or null to keep the covering scan. */
export function activeFilterIndex(where: readonly string[], department?: string | null): string | null {
  if (!where.includes("o.is_latest = 1")) return null;
  const seekable = new Set(where.map(seekableColumn).filter((c): c is string => c !== null));
  const hasNoticeType = where.some(c => c.startsWith("o.notice_type IN ("));
  for (const [column, index] of ACTIVE_FILTER_INDEXES) {
    if (!seekable.has(column)) continue;
    if (hasNoticeType && BROAD_FILTER_COLUMNS.has(column)) continue;
    if (column === "department" && department && BROAD_DEPARTMENTS.has(department)) continue;
    return index;
  }
  return null;
}

const LEAN_COVERED_GROUPS = new Set(["agency", "naics", "set_aside", "notice_type", "posted_month"]);
const RICH_COVERED_GROUPS = new Set(["agency", "naics", "psc", "set_aside", "notice_type", "place_of_performance_state", "office_state", "posted_month"]);

function facetFrom(q: Query, args: Args, archivedTable = false, groupBy?: string, forceFullFacets = false): string {
  if (q.fts) {
    const table = archivedTable ? "archived_opportunities" : "opportunities";
    const ftsTable = archivedTable ? "archived_opportunities_fts" : "opportunities_fts";
    const idx = archivedTable ? "arch_rid_facets" : "opp_rid_facets";
    return `${ftsTable} JOIN ${table} o INDEXED BY ${idx} ON o.rowid = ${ftsTable}.rowid`;
  }
  if (str(args, "solicitation_number", 100) !== undefined) {
    return archivedTable
      ? "archived_opportunities o INDEXED BY arch_solicitation"
      : "opportunities o INDEXED BY opp_solicitation";
  }
  if (!archivedTable) {
    if (bool(args, "include_earlier_versions")) return q.from;
    const seek = activeFilterIndex(q.where, canonicalDepartment(str(args, "agency", 200)));
    return `opportunities o INDEXED BY ${seek ?? "opp_facets"}`;
  }
  const hasDeadline = Boolean(date(args, "deadline_from") || date(args, "deadline_to"));
  if (bool(args, "include_earlier_versions")) {
    if (hasDeadline) return q.from;
    const hasAnyFilter =
      str(args, "agency", 200) !== undefined ||
      parsedList(args, "psc_codes").length > 0 ||
      parsedList(args, "naics_codes").length > 0 ||
      parsedList(args, "set_aside_codes").length > 0 ||
      parsedList(args, "notice_types").length > 0 ||
      str(args, "place_of_performance_state", 2) !== undefined ||
      str(args, "office_state", 2) !== undefined ||
      Boolean(date(args, "posted_from") || date(args, "posted_to"));
    if (!hasAnyFilter && (!groupBy || RICH_COVERED_GROUPS.has(groupBy))) {
      return "archived_opportunities o INDEXED BY arch_posted_facets";
    }
    return "archived_opportunities o INDEXED BY arch_facets";
  }
  if (hasDeadline) {
    return "archived_opportunities o INDEXED BY arch_deadline_posted";
  }
  const agency = str(args, "agency", 200);
  if (canonicalDepartment(agency)) {
    return "archived_opportunities o INDEXED BY arch_dept_posted";
  }
  if (canonicalSubTier(agency) || parentSubTierForOfficeAgency(agency)) {
    return "archived_opportunities o INDEXED BY arch_subtier_posted";
  }
  const exactAgency = archivedAgencyOf(args);
  if (exactAgency) return `archived_opportunities o INDEXED BY ${exactAgency.index}`;
  const pscList = parsedList(args, "psc_codes");
  const naicsList = parsedList(args, "naics_codes");
  const setAsideList = parsedList(args, "set_aside_codes");
  const noticeTypeList = parsedList(args, "notice_types");
  const richGroupCovered = !groupBy || RICH_COVERED_GROUPS.has(groupBy);
  if (!forceFullFacets && agency === undefined && richGroupCovered) {
    if (str(args, "place_of_performance_state", 2) !== undefined) {
      return "archived_opportunities o INDEXED BY arch_pop_state_posted";
    }
    if (str(args, "office_state", 2) !== undefined) {
      return "archived_opportunities o INDEXED BY arch_state_posted";
    }
    if (pscList.length > 0) {
      return "archived_opportunities o INDEXED BY arch_psc_posted";
    }
  }
  const hasFullFilter = forceFullFacets ||
    agency !== undefined ||
    pscList.length > 0 ||
    str(args, "place_of_performance_state", 2) !== undefined;
  const groupCovered = !groupBy || LEAN_COVERED_GROUPS.has(groupBy) || (groupBy === "office_state" && str(args, "office_state", 2) !== undefined);
  if (!hasFullFilter && groupCovered) {
    if (naicsList.length > 0) return "archived_opportunities o INDEXED BY arch_naics_posted";
    if (setAsideList.length > 0) return "archived_opportunities o INDEXED BY arch_set_aside_posted";
    if (noticeTypeList.length > 0) return "archived_opportunities o INDEXED BY arch_type_posted";
  }
  if (!forceFullFacets && agency === undefined && richGroupCovered && (date(args, "posted_from") || date(args, "posted_to"))) {
    return "archived_opportunities o INDEXED BY arch_posted_facets";
  }
  return "archived_opportunities o INDEXED BY arch_facets";
}

function sortedArchScanFrom(q: Query, args: Args): string {
  if (q.fts) return q.from;
  if (str(args, "solicitation_number", 100) !== undefined) {
    return "archived_opportunities o INDEXED BY arch_solicitation";
  }
  if (bool(args, "include_earlier_versions")) {
    const hasUncovered =
      str(args, "agency", 200) !== undefined ||
      Boolean(date(args, "deadline_from") || date(args, "deadline_to"));
    return hasUncovered ? q.from : "archived_opportunities o INDEXED BY arch_posted_facets";
  }
  if (date(args, "deadline_from") || date(args, "deadline_to")) {
    return "archived_opportunities o INDEXED BY arch_deadline_posted";
  }
  const agency = str(args, "agency", 200);
  if (canonicalDepartment(agency)) {
    return "archived_opportunities o INDEXED BY arch_dept_posted";
  }
  if (canonicalSubTier(agency) || parentSubTierForOfficeAgency(agency)) {
    return "archived_opportunities o INDEXED BY arch_subtier_posted";
  }
  const exactAgency = archivedAgencyOf(args);
  if (exactAgency) return `archived_opportunities o INDEXED BY ${exactAgency.index}`;
  const pscList = parsedList(args, "psc_codes");
  const naicsList = parsedList(args, "naics_codes");
  const setAsideList = parsedList(args, "set_aside_codes");
  const noticeTypeList = parsedList(args, "notice_types");
  if (agency !== undefined) {
    return q.from;
  }
  if (str(args, "place_of_performance_state", 2) !== undefined) {
    return "archived_opportunities o INDEXED BY arch_pop_state_posted";
  }
  if (str(args, "office_state", 2) !== undefined) {
    return "archived_opportunities o INDEXED BY arch_state_posted";
  }
  if (pscList.length === 1 && pscList[0].length === 4) {
    return "archived_opportunities o INDEXED BY arch_psc_posted";
  }
  if (pscList.length > 0) {
    return q.from;
  }
  if (naicsList.length === 1 && naicsList[0].length === 6) {
    return "archived_opportunities o INDEXED BY arch_naics_posted";
  }
  if (setAsideList.length === 1) {
    return "archived_opportunities o INDEXED BY arch_set_aside_posted";
  }
  if (noticeTypeList.length === 1) {
    return "archived_opportunities o INDEXED BY arch_type_posted";
  }
  if (!naicsList.length && !setAsideList.length && !noticeTypeList.length) {
    return (date(args, "posted_from") || date(args, "posted_to"))
      ? "archived_opportunities o INDEXED BY arch_posted_facets"
      : "archived_opportunities o INDEXED BY arch_latest_posted";
  }
  return q.from;
}

async function archiveShardInDateRange(hdb: Database, args: Args): Promise<boolean> {
  const pFrom = date(args, "posted_from");
  const pTo = date(args, "posted_to");
  if (!pFrom && !pTo) return true;
  const res = await hdb.prepare(
    "SELECT key, value FROM history_status WHERE key IN ('earliest_posted_date', 'latest_posted_date', 'retention_cutoff_posted_date')"
  ).bind().all<{key: string; value: string}>().catch(() => ({results: [] as {key: string; value: string}[]}));
  let minD: string | null = null;
  let maxD: string | null = null;
  for (const r of res.results ?? []) {
    let val: unknown = r.value;
    try { val = JSON.parse(r.value); } catch { /* plain */ }
    if (typeof val === "string" && DATE.test(val)) {
      if (r.key === "earliest_posted_date") minD = val;
      if (r.key === "latest_posted_date") maxD = val;
    }
  }
  if (pFrom && maxD && pFrom > maxD) return false;
  if (pTo && minD && pTo < minD) return false;
  return true;
}

/** Most notices leave the place of performance blank. When filtering on it,
 * count the other matches whose contracting office is in that state. */
function officeStateQuery(db: Database, args: Args, now: Date, opts: QueryOptions = {}): {state: string; statement: Statement} | undefined {
  const state = str(args, "place_of_performance_state", 2)?.toUpperCase();
  if (!state || str(args, "office_state", 2) !== undefined) return undefined;
  const patchedArgs = {...args, place_of_performance_state: undefined, office_state: state};
  const q = buildQuery(patchedArgs, now, opts);
  q.where.push("o.pop_state IS NULL");
  // On archive, arch_state_posted covers pop_state & psc_code so we seek office_state directly instead of scanning arch_facets.
  return {state, statement: db.prepare(`SELECT COUNT(*) AS n FROM ${facetFrom(q, patchedArgs, Boolean(opts.archivedTable), undefined, !opts.archivedTable)}${whereSql(q)}`).bind(...q.params)};
}

function officeStateHint(state: string | undefined, rows: Row[] | undefined): string | undefined {
  const n = rows?.[0]?.n ?? 0;
  if (!state || !n) return undefined;
  return `${n} more matching notices leave the place of performance blank but have a contracting office in ${state}; set office_state to "${state}" (instead of place_of_performance_state) to include them. An office's state is not always where the work happens.`;
}

/** Without a notice type filter, results mix in award notices and
 * justifications, which take no responses. Count them so answers can say so. */
const NO_RESPONSE_SQL_LIST = NO_RESPONSE_TYPES.map(t => `'${t.replace(/'/g, "''")}'`).join(", ");

function noResponseSelect(args: Args, skip = false, hidden = "0"): string {
  if (skip || list(args, "notice_types", /./, "a SAM.gov notice type", NOTICE_TYPES).length) return "";
  return `, COALESCE(SUM(CASE ${hidden === "0" ? "" : `WHEN ${hidden} THEN 0 `}WHEN o.notice_type IN (${NO_RESPONSE_SQL_LIST}) THEN 1 ELSE 0 END), 0) AS nr`;
}

function noResponseNote(n: number, total: number): string | undefined {
  if (!n) return undefined;
  const verb = n === 1 ? "is an award notice or justification" : "are award notices or justifications";
  return `${n} of the ${total} matches ${verb}, which take no responses; set notice_types (e.g. Solicitation, Combined Synopsis/Solicitation) to leave them out.`;
}

export function publicLink(noticeId: string): string {
  return `https://sam.gov/opp/${noticeId}/view`;
}

function award(row: Row) {
  if (!row.award_number && !row.awardee && row.award_amount === null && !row.award_date) return undefined;
  // An awardee alone on a notice that is not an award or justification is
  // stray text in the file (e.g. a ZIP code), not an award.
  if (!NO_RESPONSE_TYPES.includes(row.notice_type) && !row.award_number && row.award_amount === null && !row.award_date) return undefined;
  return {number: row.award_number, date: row.award_date, amount: row.award_amount, awardee: row.awardee};
}

function place(row: Row) {
  const value = {street: row.pop_street, city: row.pop_city, state: row.pop_state, zip: row.pop_zip, country: row.pop_country};
  return Object.values(value).some(v => v) ? value : undefined;
}

function naicsFields(code: unknown) {
  const info = lookupNaics(code);
  if (!info) return {};
  return {
    naics_description: info.title,
    ...(info.retired ? {naics_retired_year: info.retired} : {}),
  };
}

function formatGroupRow(groupBy: string, value: string | null, count: number) {
  const label = value ?? "(blank)";
  if (groupBy === "naics" && value) {
    const info = lookupNaics(value);
    if (info) {
      return {
        value: label,
        description: info.title,
        ...(info.retired ? {retired_year: info.retired} : {}),
        count,
      };
    }
  }
  return {value: label, count};
}

/** SAM.gov's file drops the time zone from some deadlines (December 2026: DARPA-SN-27-19, "2026-12-23T14:00:00").
 *  The loader reads those in the contracting office's time zone (US Eastern when unknown) to fill
 *  response_deadline_utc; this names that zone, e.g. "US Eastern (-05:00)". Undefined for zoned deadlines. */
export function assumedDeadlineZone(row: Row): string | undefined {
  const deadline = typeof row.response_deadline === "string" ? row.response_deadline : "";
  if (!/^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?)?$/.test(deadline)) return undefined;
  const offset = assumedDeadlineOffset(deadline, row.response_deadline_utc);
  if (!offset) return undefined;
  return isEasternOffsetAt(offset, row.response_deadline_utc) ? `US Eastern (${offset})` : `UTC${offset}`;
}
export const ASSUMED_ZONE_SEARCH_NOTE = "Results with response_deadline_assumed_zone have no time zone on their deadline in SAM.gov's file; the deadline is read in that zone (the contracting office's local time) for sorting and filtering. Confirm the time on the sam.gov page.";
function zonelessDeadlineNote(row: Row): string | undefined {
  if (!/T\d{2}:\d{2}(:\d{2})?$/.test(row.response_deadline ?? "")) return undefined;
  const zone = assumedDeadlineZone(row);
  const office = row.office_state ? ` (office in ${row.office_state})` : "";
  return zone
    ? `SAM.gov's file gives this response deadline without a time zone. It is read here as ${zone}, the contracting office's local time${office}; confirm on the sam.gov page.`
    : `SAM.gov's file gives this response deadline without a time zone. It is most likely the contracting office's local time${office}; confirm on the sam.gov page.`;
}

function summary(row: Row, isArchived = false) {
  return {
    notice_id: row.notice_id,
    title: row.title,
    solicitation_number: row.solicitation_number,
    notice_type: row.notice_type,
    department: row.department,
    sub_tier: row.sub_tier,
    office: row.office,
    posted_date: row.posted_date,
    response_deadline: row.response_deadline,
    response_deadline_assumed_zone: assumedDeadlineZone(row),
    set_aside: row.set_aside_code ? {code: row.set_aside_code, name: row.set_aside} : undefined,
    naics_code: row.naics_code,
    ...naicsFields(row.naics_code),
    psc_code: row.psc_code,
    place_of_performance: place(row),
    award: award(row),
    ...(isArchived ? {archived: true, archived_on: row.archived_on} : {}),
    superseded_by_newer_version: row.is_latest === 0 ? true : undefined,
    link: publicLink(row.notice_id),
  };
}

const LARGE_ROLLUP_STATUS_KEYS = [
  "explorer_overview_rollup", "explorer_nt_rollups", "explorer_sa_rollups", "explorer_agency_rollups", "explorer_summary_rollups",
  "archive_explorer_overview_rollup", "archive_explorer_nt_rollups", "archive_explorer_sa_rollups", "archive_explorer_agency_rollups", "archive_explorer_summary_rollups",
  "archive_latest_50_rows", "archive_loaded_stamp", "archive_loading_started_at", "active_overview_rollup",
].map(k => `'${k}'`).join(", ");

async function status(db: Database, table = "load_status"): Promise<Row> {
  const {results} = await db.prepare(
    `SELECT key, value FROM ${table} WHERE key NOT IN (${LARGE_ROLLUP_STATUS_KEYS})`
  ).bind().all<{key: string; value: string}>();
  return Object.fromEntries(results.filter(r => r.key !== LOADING_KEY).map(r => [r.key, JSON.parse(r.value)]));
}

// The opportunities loader sets this load_status key before it writes rows and
// clears it with its final status write. A marker older than LOADING_MAX_MS is
// left over from a load that crashed and is ignored.
const LOADING_KEY = "loading_started_at";
const LOADING_MAX_MS = 30 * 60_000;
const REFRESHING = "SAM.gov opportunity data is refreshing. Try again in about 2 minutes; confirm deadlines on SAM.gov.";
// A load that still fails after its retries keeps the marker and writes this key (which file, when, how far);
// once the marker ages out, answers show rows from two files under the old file_date until the next good load
// deletes it, so every opportunities answer says so.
const INCOMPLETE_KEY = "load_incomplete";

function parseIncomplete(value: unknown): Row | undefined {
  if (value === null || value === undefined || value === "") return undefined;
  let parsed: unknown = value;
  if (typeof value === "string") { try { parsed = JSON.parse(value); } catch { parsed = undefined; } }
  return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed as Row : {};
}

/** The public part of a load_incomplete record (no error text), or undefined when the last load finished. */
export function loadIncomplete(value: unknown): Row | undefined {
  const rec = parseIncomplete(value);
  if (!rec) return undefined;
  const text = (v: unknown) => (typeof v === "string" ? v : null);
  const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  return {file_date_part_written: text(rec.file_date_part_written), failed_at: text(rec.failed_at),
    steps_written: num(rec.steps_written), steps: num(rec.steps)};
}

/** The note every opportunities answer carries while the last load is incomplete. */
export function loadIncompleteNote(value: unknown, asOf: string | null | undefined): string | undefined {
  const rec = loadIncomplete(value);
  if (!rec) return undefined;
  const file = rec.file_date_part_written ? `the ${rec.file_date_part_written} SAM.gov opportunities file` : "the newest SAM.gov opportunities file";
  return `INCOMPLETE LOAD: loading ${file} stopped part-way${rec.failed_at ? ` (${rec.failed_at})` : ""}. Until the next load finishes, results may mix rows from that file with the ${asOf ? `${asOf} file named in data_as_of` : "previous file"}; confirm details on SAM.gov.`;
}

/** dataFreshness for opportunities, plus the incomplete-load note when the last load stopped part-way. */
function opportunityFreshness(asOf: string | null, now: Date, incomplete?: unknown) {
  const freshness = dataFreshness("opportunities", asOf, now);
  const note = loadIncompleteNote(incomplete, asOf);
  return note ? {...freshness, notes: [...freshness.notes, note]} : freshness;
}

/** Whether a loading_started_at value (JSON text) names a load still in progress. */
export function loadingMarkerFresh(value: string | null | undefined, now: Date): boolean {
  if (!value) return false;
  let text: unknown = value;
  try { text = JSON.parse(value); } catch {}
  const started = typeof text === "string" ? Date.parse(text) : Number.NaN;
  return Number.isFinite(started) && Math.abs(now.getTime() - started) < LOADING_MAX_MS;
}

const LOAD_SQL = `SELECT (SELECT value FROM load_status WHERE key = 'file_date') AS file_date,
  (SELECT value FROM load_status WHERE key = '${LOADING_KEY}') AS loading_started_at,
  (SELECT value FROM load_status WHERE key = '${INCOMPLETE_KEY}') AS load_incomplete`;
const HISTORY_LOAD_SQL = `SELECT (SELECT value FROM history_status WHERE key = 'file_date') AS file_date,
  (SELECT value FROM history_status WHERE key = '${LOADING_KEY}') AS loading_started_at,
  (SELECT value FROM history_status WHERE key = 'retention_cutoff_posted_date') AS cutoff_date`;

/** Runs the statements and the file date in one D1 batch, so every count and
 * page comes from the same snapshot; refuses while a load is being written. */
async function readSnapshot(db: Database, now: Date, statements: (Statement | undefined)[], loadSql = LOAD_SQL): Promise<{asOf: string | null; cutoff?: string | null; incomplete?: unknown; results: (Row[] | undefined)[]}> {
  const present = statements.filter((s): s is Statement => s !== undefined);
  const all = [db.prepare(loadSql).bind(), ...present];
  const [load, ...rest] = db.batch ? await db.batch(all) : await Promise.all(all.map(s => s.all<Row>()));
  const status = load.results[0] as Row | undefined;
  if (loadingMarkerFresh(status?.loading_started_at, now)) throw new ToolError(REFRESHING);
  let i = 0;
  return {
    asOf: status?.file_date ? JSON.parse(status.file_date) : null,
    cutoff: status?.cutoff_date ? JSON.parse(status.cutoff_date) : null,
    incomplete: status?.load_incomplete ?? undefined,
    results: statements.map(s => (s ? rest[i++].results : undefined)),
  };
}

const SUMMARY_COLUMNS = "o.notice_id, o.title, o.solicitation_number, o.notice_type, o.department, o.sub_tier, o.office, o.posted_date, o.posted_at, o.response_deadline, o.response_deadline_utc, o.set_aside_code, o.set_aside, o.naics_code, o.psc_code, o.pop_street, o.pop_city, o.pop_state, o.pop_zip, o.pop_country, o.award_number, o.award_date, o.award_amount, o.awardee, o.is_latest";
const ARCHIVED_SUMMARY_COLUMNS = `${SUMMARY_COLUMNS}, o.archived_on`;

function hasActionableDeadline(row: Row, isArchived: boolean, includePastDeadlines: boolean, nowUtc: string): boolean {
  if (isArchived) return false;
  if (NO_RESPONSE_TYPES.includes(String(row.notice_type ?? ""))) return false;
  const dl = row.response_deadline_utc;
  if (dl === null || dl === undefined || dl === "") return false;
  return includePastDeadlines || String(dl) >= nowUtc;
}

function compareEntries(
  a: {row: Row; isArchived: boolean; adjScore?: number},
  b: {row: Row; isArchived: boolean; adjScore?: number},
  sort: string,
  includePastDeadlines: boolean,
  nowUtc: string,
): number {
  if (sort === "relevance") {
    const sa = Number(a.row._score ?? 0), sb = Number(b.row._score ?? 0);
    if (sa !== sb) return sa - sb;
    if ((a.row.posted_date ?? "") !== (b.row.posted_date ?? "")) return (b.row.posted_date ?? "").localeCompare(a.row.posted_date ?? "");
    return String(a.row.notice_id).localeCompare(String(b.row.notice_id));
  }
  if (sort === "newest") {
    if ((a.row.posted_at ?? "") !== (b.row.posted_at ?? "")) return (b.row.posted_at ?? "").localeCompare(a.row.posted_at ?? "");
    return String(a.row.notice_id).localeCompare(String(b.row.notice_id));
  }
  // deadline: actionable response deadlines ascending first; award notices, J&As, archived, and blank deadlines after by posted_at DESC
  const aa = hasActionableDeadline(a.row, a.isArchived, includePastDeadlines, nowUtc);
  const ab = hasActionableDeadline(b.row, b.isArchived, includePastDeadlines, nowUtc);
  if (aa !== ab) return aa ? -1 : 1;
  if (aa && ab) {
    const da = String(a.row.response_deadline_utc), dbVal = String(b.row.response_deadline_utc);
    if (da !== dbVal) return da.localeCompare(dbVal);
  }
  if ((a.row.posted_at ?? "") !== (b.row.posted_at ?? "")) return (b.row.posted_at ?? "").localeCompare(a.row.posted_at ?? "");
  return String(a.row.notice_id).localeCompare(String(b.row.notice_id));
}

function historyWindowYears(historyDb?: Database, historyDbOlder?: Database): 3 | 6 {
  return historyDbOlder || (historyDb?.retentionYears ?? 0) >= 6 ? 6 : 3;
}

function relevanceScoreSql(ftsTable: string, archivedShard: boolean): string {
  const liveMult = archivedShard ? "1.0" : "1.75";
  return `(bm25(${ftsTable}, 10.0, 1.0) * ${liveMult} * (1.0 + 0.04 * MAX(0, MIN(6, COALESCE(CAST(substr(o.posted_date, 1, 4) AS INTEGER), 2020) - 2020))))`;
}

// ---------- tools ----------

async function searchOpportunitiesOnce(db: Database, args: Args, now = new Date(), historyDb?: Database, historyDbOlder?: Database) {
  unknownKeys(args, SEARCH_ARGS);
  const includeArchived = bool(args, "include_archived");
  const includePastDeadlines = bool(args, "include_past_deadlines");
  const limit = int(args, "limit", 25, 1, 100);
  const offset = int(args, "offset", 0, 0, MAX_OFFSET);
  const q = buildQuery(args, now, {includeArchivedMode: includeArchived});
  const explicitSort = str(args, "sort", 20);
  const sort = explicitSort ?? (includeArchived ? (q.fts ? "relevance" : "newest") : "deadline");
  const nowUtc = now.toISOString().slice(0, 19) + "Z";
  const noRespSqlList = NO_RESPONSE_TYPES.map(t => `'${t.replace(/'/g, "''")}'`).join(", ");

  const orderFor = (ftsTable: string, archivedShard = false) => {
    if (sort === "relevance") {
      if (!q.fts) throw new ToolError("sort=relevance needs keywords.");
      const expr = includeArchived && historyDb ? relevanceScoreSql(ftsTable, archivedShard) : `bm25(${ftsTable}, 10.0, 1.0)`;
      return `${expr}, o.posted_date DESC, o.notice_id`;
    }
    if (sort === "newest") return archivedShard ? "o.posted_date DESC, o.posted_at DESC, o.notice_id ASC" : "o.posted_at DESC, o.notice_id";
    if (sort === "deadline") {
      if (archivedShard) return "o.posted_date DESC, o.posted_at DESC, o.notice_id ASC";
      const dlCond = includePastDeadlines && !includeArchived
        ? `o.response_deadline_utc IS NOT NULL`
        : `o.response_deadline_utc IS NOT NULL AND o.response_deadline_utc >= '${nowUtc}'`;
      const actionableSql = `(o.notice_type NOT IN (${noRespSqlList}) AND ${dlCond})`;
      return `CASE WHEN ${actionableSql} THEN 0 ELSE 1 END ASC, CASE WHEN ${actionableSql} THEN o.response_deadline_utc END ASC, o.posted_at DESC, o.notice_id`;
    }
    throw new ToolError("sort must be deadline, newest, or relevance.");
  };

  // Deferred-rowid covering scan for active opportunities: evaluates WHERE + ORDER BY
  // inside opp_rid_facets (and opportunities_fts for keywords) without touching full
  // main-table description pages until after LIMIT/OFFSET narrows to the page rows.
  const canDeferActive = str(args, "solicitation_number", 100) === undefined;
  const buildActiveRowsStmt = (where: string, rowLimit: number, rowOffset?: number, includeScore = false): Statement => {
    const order = orderFor("opportunities_fts", false);
    const limitClause = rowOffset !== undefined ? "LIMIT ? OFFSET ?" : "LIMIT ?";
    const tailParams = rowOffset !== undefined ? [rowLimit, rowOffset] : [rowLimit];
    if (!canDeferActive) {
      const scoreSel = includeScore && q.fts && sort === "relevance" ? `, ${relevanceScoreSql("opportunities_fts", false)} AS _score` : "";
      const solFrom = !q.fts ? "opportunities o INDEXED BY opp_solicitation" : q.from;
      return db.prepare(`SELECT ${SUMMARY_COLUMNS}${scoreSel} FROM ${solFrom}${where} ORDER BY ${order} ${limitClause}`).bind(...q.params, ...tailParams);
    }
    const innerFrom = q.fts
      ? "opportunities_fts JOIN opportunities o INDEXED BY opp_rid_facets ON o.rowid = opportunities_fts.rowid"
      : `opportunities o INDEXED BY ${activeFilterIndex(q.where, canonicalDepartment(str(args, "agency", 200))) ?? "opp_rid_facets"}`;
    if (sort === "relevance") {
      if (!q.fts) throw new ToolError("sort=relevance needs keywords.");
      const scoreExpr = includeArchived && historyDb ? relevanceScoreSql("opportunities_fts", false) : "bm25(opportunities_fts, 10.0, 1.0)";
      const outerScore = includeScore ? ", top._score" : "";
      return db.prepare(
        `SELECT ${SUMMARY_COLUMNS}${outerScore}
         FROM (
           SELECT o.rowid AS _rid, ${scoreExpr} AS _score, o.posted_date AS _pd, o.notice_id AS _nid
           FROM ${innerFrom}${where}
           ORDER BY _score ASC, _pd DESC, _nid ASC
           ${limitClause}
         ) top
         JOIN opportunities o ON o.rowid = top._rid
         ORDER BY top._score ASC, top._pd DESC, top._nid ASC`
      ).bind(...q.params, ...tailParams);
    }
    if (sort === "newest") {
      return db.prepare(
        `SELECT ${SUMMARY_COLUMNS}
         FROM (
           SELECT o.rowid AS _rid, o.posted_at AS _pa, o.notice_id AS _nid
           FROM ${innerFrom}${where}
           ORDER BY o.posted_at DESC, o.notice_id ASC
           ${limitClause}
         ) top
         JOIN opportunities o ON o.rowid = top._rid
         ORDER BY top._pa DESC, top._nid ASC`
      ).bind(...q.params, ...tailParams);
    }
    if (sort === "deadline") {
      const dlCond = includePastDeadlines && !includeArchived
        ? `o.response_deadline_utc IS NOT NULL`
        : `o.response_deadline_utc IS NOT NULL AND o.response_deadline_utc >= '${nowUtc}'`;
      const actionableSql = `(o.notice_type NOT IN (${noRespSqlList}) AND ${dlCond})`;
      return db.prepare(
        `SELECT ${SUMMARY_COLUMNS}
         FROM (
           SELECT o.rowid AS _rid,
                  CASE WHEN ${actionableSql} THEN 0 ELSE 1 END AS _act,
                  CASE WHEN ${actionableSql} THEN o.response_deadline_utc END AS _dl,
                  o.posted_at AS _pa,
                  o.notice_id AS _nid
           FROM ${innerFrom}${where}
           ORDER BY _act ASC, _dl ASC, _pa DESC, _nid ASC
           ${limitClause}
         ) top
         JOIN opportunities o ON o.rowid = top._rid
         ORDER BY top._act ASC, top._dl ASC, top._pa DESC, top._nid ASC`
      ).bind(...q.params, ...tailParams);
    }
    throw new ToolError("sort must be deadline, newest, or relevance.");
  };

  const noRespSelect = noResponseSelect(args);
  if (!includeArchived || !historyDb) {
    const where = whereSql(q);
    const office = officeStateQuery(db, args, now);
    const counted = countWithArchiveDay(q, now);
    const {asOf, incomplete, results: [count, page, officeRows]} = await readSnapshot(db, now, [
      db.prepare(`SELECT ${counted.n}${noResponseSelect(args, false, counted.hidden)} FROM ${facetFrom(q, args, false)}${counted.where}`).bind(...counted.params),
      buildActiveRowsStmt(where, limit, offset, false),
      office?.statement,
    ]);
    const total = count?.[0]?.n ?? 0;
    const results = (page ?? []).map(r => summary(r, false));
    const hint = officeStateHint(office?.state, officeRows);
    const noResponse = Number(count?.[0]?.nr ?? 0);
    const {notes: freshnessNotes, ...freshness} = opportunityFreshness(asOf, now, incomplete);
    const archiveDay = archiveDayNote(Number(count?.[0]?.archive_day ?? 0));
    const notes = [...q.notes, ...(archiveDay ? [archiveDay] : []), ...freshnessNotes];
    if (includeArchived && !historyDb) notes.push("Archived notice history is not configured on this instance; showing active notices only.");
    const typeNote = noResponseNote(noResponse, total);
    if (typeNote) notes.push(typeNote);
    if (hint) notes.push(hint);
    if (total === 0) {
      const miss = await agencyMissNote(db, [str(args, "agency", 200) ?? ""]);
      if (miss) notes.push(miss.note);
    }
    // The awardee note goes before the closing "No ... matched" advice.
    if (total === 0 && str(args, "keywords") !== undefined && !notes.includes(KEYWORD_AWARDEE_NOTE)) notes.push(KEYWORD_AWARDEE_NOTE);
    if (total === 0) {
      const past = bool(args, "include_past_deadlines") ? "" : " include_past_deadlines,";
      const arch = historyDb ? " include_archived," : "";
      const archWindow = `${historyWindowYears(historyDb, historyDbOlder)}-year`;
      notes.push(`No active notices matched. Try fewer filters, a NAICS prefix,${past}${arch} or a wider date range.${historyDb ? ` Set include_archived to true to search the ${archWindow} archive.` : " Archived notices are not searchable here."}`);
    }
    const rawNext = offset + results.length < total ? offset + results.length : null;
    if (rawNext !== null && rawNext > MAX_OFFSET) {
      notes.push("Paging stops at offset 25,000; narrow filters (e.g. posted_from/posted_to, agency, or naics_codes) to inspect older matches.");
    }
    return {
      total_matches: total,
      returned: results.length,
      offset,
      next_offset: rawNext !== null && rawNext <= MAX_OFFSET ? rawNext : null,
      data_as_of: asOf,
      ...freshness,
      results,
      notes,
      source: SOURCE,
    };
  }

  // Cross-DB search across active DB + rolling 6-year archive shards in parallel
  const fetchWindow = offset + limit;
  if (fetchWindow > MAX_ARCHIVED_FETCH_WINDOW) {
    throw new ToolError(
      `include_archived paging supports offset + limit up to ${MAX_ARCHIVED_FETCH_WINDOW} (got ${fetchWindow}). Narrow filters (e.g. posted_from/posted_to, agency, or naics_codes) to inspect older matches.`
    );
  }
  const hq = buildQuery(args, now, {archivedTable: true, includeArchivedMode: true});
  const histOrder = orderFor("archived_opportunities_fts", true);
  const wantRelevanceScore = sort === "relevance";
  const histScore = hq.fts && wantRelevanceScore ? `, ${relevanceScoreSql("archived_opportunities_fts", true)} AS _score` : "";
  const activeWhere = whereSql(q);
  const histWhere = whereSql(hq);
  const activeOffice = officeStateQuery(db, args, now, {includeArchivedMode: true});
  const unfilteredArch =
    !hq.fts &&
    parsedList(args, "notice_types").length === 0 &&
    parsedList(args, "naics_codes").length === 0 &&
    parsedList(args, "psc_codes").length === 0 &&
    parsedList(args, "set_aside_codes").length === 0 &&
    str(args, "agency", 200) === undefined &&
    str(args, "place_of_performance_state", 2) === undefined &&
    str(args, "office_state", 2) === undefined &&
    str(args, "solicitation_number", 100) === undefined &&
    !date(args, "posted_from") &&
    !date(args, "posted_to") &&
    !date(args, "deadline_from") &&
    !date(args, "deadline_to") &&
    !bool(args, "include_earlier_versions");

  const histDbs = [historyDb, historyDbOlder].filter((d): d is Database => Boolean(d));
  const archAgency = str(args, "agency", 200);
  const hasCanonDept = Boolean(canonicalDepartment(archAgency));
  const hasCanonSubTier = Boolean(canonicalSubTier(archAgency));
  const hasParentSubTier = Boolean(parentSubTierForOfficeAgency(archAgency));
  const hasIndexedAgency = hasCanonDept || hasCanonSubTier || hasParentSubTier;
  const archPscList = parsedList(args, "psc_codes");
  const isPscRangeOnly =
    archAgency === undefined &&
    str(args, "place_of_performance_state", 2) === undefined &&
    str(args, "office_state", 2) === undefined &&
    archPscList.length > 0 &&
    !(archPscList.length === 1 && archPscList[0].length === 4);
  const useArchCoveringFacetWindow =
    !hq.fts &&
    !hasIndexedAgency &&
    str(args, "solicitation_number", 100) === undefined &&
    !date(args, "deadline_from") &&
    !date(args, "deadline_to") &&
    (archAgency !== undefined || isPscRangeOnly);
  const coveringWindowIndex = (!bool(args, "include_earlier_versions") && isPscRangeOnly)
    ? "arch_psc_posted"
    : archivedAgencyOf(args)?.index ?? "arch_facets";
  const archNoticeTypes = list(args, "notice_types", /./, "a SAM.gov notice type", NOTICE_TYPES);
  const useArchMultiTypeUnion =
    !hq.fts &&
    !hasIndexedAgency &&
    !useArchCoveringFacetWindow &&
    str(args, "solicitation_number", 100) === undefined &&
    !bool(args, "include_earlier_versions") &&
    !date(args, "deadline_from") &&
    !date(args, "deadline_to") &&
    str(args, "office_state", 2) === undefined &&
    str(args, "place_of_performance_state", 2) === undefined &&
    archPscList.length === 0 &&
    archNoticeTypes.length >= 2 &&
    archNoticeTypes.length <= 5;
  const popStateForFts = hq.fts && str(args, "office_state", 2) === undefined
    ? str(args, "place_of_performance_state", 2)?.toUpperCase()
    : undefined;
  const archRowScanFrom = sortedArchScanFrom(hq, args);
  const buildHistRowsStmt = (hdb: Database): Statement => {
    if (useArchCoveringFacetWindow) {
      const noRespCol = noRespSelect ? `, CASE WHEN o.notice_type IN (${NO_RESPONSE_SQL_LIST}) THEN 1 ELSE 0 END AS _nr` : "";
      const noRespAgg = noRespSelect ? ", COALESCE(SUM(_nr), 0) AS _nr_tot" : "";
      const noRespOut = noRespSelect ? ", totals._nr_tot AS _cand_nr" : "";
      return hdb.prepare(
        `WITH cand AS MATERIALIZED (
           SELECT o.rowid AS _rid, COALESCE(o.posted_date, '') AS _pd${noRespCol}
           FROM archived_opportunities o INDEXED BY ${coveringWindowIndex}${histWhere}
         ),
         totals AS (
           SELECT COUNT(_rid) AS _n${noRespAgg} FROM cand
         ),
         cutoff AS (
           SELECT _pd FROM cand ORDER BY _pd DESC LIMIT 1 OFFSET ?
         ),
         top_rows AS (
           SELECT ${ARCHIVED_SUMMARY_COLUMNS}
           FROM archived_opportunities o
           JOIN (SELECT _rid FROM cand WHERE _pd >= COALESCE((SELECT _pd FROM cutoff), '')) top ON o.rowid = top._rid
           ORDER BY ${histOrder}
           LIMIT ?
         )
         SELECT o.*, totals._n AS _cand_total${noRespOut}
         FROM totals
         LEFT JOIN top_rows o ON 1 = 1
         ORDER BY ${histOrder}`
      ).bind(...hq.params, Math.max(0, fetchWindow - 1), fetchWindow);
    }
    if (hq.fts) {
      const noRespCol = noRespSelect ? `, CASE WHEN o.notice_type IN (${NO_RESPONSE_SQL_LIST}) THEN 1 ELSE 0 END AS _nr` : "";
      const outerScore = wantRelevanceScore ? ", top._score" : "";
      // Narrow fts_hits columns: relevance sort only needs _pd (not _pa); newest/deadline sort only needs _pa (not _pd).
      const sortColsSelect = wantRelevanceScore ? "o.posted_date AS _pd, o.notice_id AS _nid" : "o.posted_at AS _pa, o.notice_id AS _nid";
      const sortColsInner = wantRelevanceScore ? "_score, _pd, _nid" : "_pa, _nid";
      const innerOrder = wantRelevanceScore ? "_score ASC, _pd DESC, _nid ASC" : "_pa DESC, _nid ASC";
      const finalOrder = wantRelevanceScore ? "o._score ASC, o.posted_date DESC, o.notice_id ASC" : "o.posted_at DESC, o.notice_id ASC";
      if (popStateForFts) {
        // Fold place_of_performance_state + office_state hint count into ONE single-pass FTS5 CTE
        // so FTS5 runs once instead of 3x (count + rows + officeStateQuery).
        const hqFolded = buildQuery({...args, place_of_performance_state: undefined}, now, {archivedTable: true, includeArchivedMode: true});
        hqFolded.where.push("(o.pop_state = ? OR (o.pop_state IS NULL AND o.office_state = ?))");
        hqFolded.params.push(popStateForFts, popStateForFts);
        const scoreExpr = wantRelevanceScore
          ? `, CASE WHEN o.pop_state = ? THEN ${relevanceScoreSql("archived_opportunities_fts", true)} ELSE 0 END AS _score`
          : "";
        const scoreParams = wantRelevanceScore ? [popStateForFts] : [];
        const noRespAgg = noRespSelect ? ", COALESCE(SUM(CASE WHEN _pop = ? THEN _nr ELSE 0 END), 0) AS _nr_tot" : "";
        const noRespOut = noRespSelect ? ", totals._nr_tot AS _cand_nr" : "";
        const nrParams = noRespSelect ? [popStateForFts] : [];
        return hdb.prepare(
          `WITH fts_hits AS MATERIALIZED (
             SELECT o.rowid AS _rid${scoreExpr}, ${sortColsSelect},
                    o.pop_state AS _pop, o.office_state AS _off${noRespCol}
             FROM archived_opportunities_fts
             JOIN archived_opportunities o INDEXED BY arch_rid_facets ON o.rowid = archived_opportunities_fts.rowid${whereSql(hqFolded)}
           ),
           totals AS (
             SELECT COALESCE(SUM(CASE WHEN _pop = ? THEN 1 ELSE 0 END), 0) AS _n${noRespAgg},
                    COALESCE(SUM(CASE WHEN _pop IS NULL AND _off = ? THEN 1 ELSE 0 END), 0) AS _off_n
             FROM fts_hits
           ),
           top_rows AS (
             SELECT ${ARCHIVED_SUMMARY_COLUMNS}${outerScore}
             FROM (
               SELECT _rid, ${sortColsInner}
               FROM fts_hits
               WHERE _pop = ?
               ORDER BY ${innerOrder}
               LIMIT ?
             ) top
             JOIN archived_opportunities o ON o.rowid = top._rid
           )
           SELECT o.*, totals._n AS _cand_total${noRespOut}, totals._off_n AS _cand_off
           FROM totals
           LEFT JOIN top_rows o ON 1 = 1
           ORDER BY ${finalOrder}`
        ).bind(...scoreParams, ...hqFolded.params, popStateForFts, ...nrParams, popStateForFts, popStateForFts, fetchWindow);
      }
      const innerScore = wantRelevanceScore ? `, ${relevanceScoreSql("archived_opportunities_fts", true)} AS _score` : "";
      const noRespAgg = noRespSelect ? ", COALESCE(SUM(_nr), 0) AS _nr_tot" : "";
      const noRespOut = noRespSelect ? ", totals._nr_tot AS _cand_nr" : "";
      return hdb.prepare(
        `WITH fts_hits AS MATERIALIZED (
           SELECT o.rowid AS _rid${innerScore}, ${sortColsSelect}${noRespCol}
           FROM archived_opportunities_fts
           JOIN archived_opportunities o INDEXED BY arch_rid_facets ON o.rowid = archived_opportunities_fts.rowid${histWhere}
         ),
         totals AS (
           SELECT COUNT(_rid) AS _n${noRespAgg} FROM fts_hits
         ),
         top_rows AS (
           SELECT ${ARCHIVED_SUMMARY_COLUMNS}${outerScore}
           FROM (
             SELECT _rid, ${sortColsInner}
             FROM fts_hits
             ORDER BY ${innerOrder}
             LIMIT ?
           ) top
           JOIN archived_opportunities o ON o.rowid = top._rid
         )
         SELECT o.*, totals._n AS _cand_total${noRespOut}
         FROM totals
         LEFT JOIN top_rows o ON 1 = 1
         ORDER BY ${finalOrder}`
      ).bind(...hq.params, fetchWindow);
    }
    if (useArchMultiTypeUnion) {
      const branches: string[] = [];
      const branchParams: unknown[] = [];
      for (const nt of archNoticeTypes) {
        const hqNt = buildQuery({...args, notice_types: [nt]}, now, {archivedTable: true, includeArchivedMode: true});
        branches.push(
          `SELECT _rid, _pd, _pa, _nid FROM (
             SELECT o.rowid AS _rid, o.posted_date AS _pd, o.posted_at AS _pa, o.notice_id AS _nid
             FROM archived_opportunities o INDEXED BY arch_type_posted${whereSql(hqNt)}
             ORDER BY o.posted_date DESC, o.posted_at DESC, o.notice_id ASC
             LIMIT ?
           )`
        );
        branchParams.push(...hqNt.params, fetchWindow);
      }
      return hdb.prepare(
        `SELECT ${ARCHIVED_SUMMARY_COLUMNS}
         FROM (
           SELECT _rid FROM (
             ${branches.join(" UNION ALL ")}
           )
           ORDER BY _pd DESC, _pa DESC, _nid ASC
           LIMIT ?
         ) top
         JOIN archived_opportunities o ON o.rowid = top._rid
         ORDER BY ${histOrder}`
      ).bind(...branchParams, fetchWindow);
    }
    if (str(args, "solicitation_number", 100) === undefined) {
      return hdb.prepare(
        `SELECT ${ARCHIVED_SUMMARY_COLUMNS}
         FROM (SELECT o.rowid AS _rid FROM ${archRowScanFrom}${histWhere} ORDER BY ${histOrder} LIMIT ?) top
         JOIN ${hq.from} ON o.rowid = top._rid
         ORDER BY ${histOrder}`
      ).bind(...hq.params, fetchWindow);
    }
    return hdb.prepare(
      `SELECT ${ARCHIVED_SUMMARY_COLUMNS}${histScore} FROM archived_opportunities o INDEXED BY arch_solicitation${histWhere} ORDER BY ${histOrder} LIMIT ?`
    ).bind(...hq.params, fetchWindow);
  };
  const [actSnap, ...histSnaps] = await Promise.all([
    readSnapshot(db, now, [
      db.prepare(`SELECT COUNT(*) AS n${noRespSelect} FROM ${facetFrom(q, args, false)}${activeWhere}`).bind(...q.params),
      buildActiveRowsStmt(activeWhere, fetchWindow, undefined, wantRelevanceScore),
      activeOffice?.statement,
    ]),
    ...histDbs.map(async hdb => {
      if (histDbs.length > 1 && !await archiveShardInDateRange(hdb, args)) {
        const metaOnly = await readSnapshot(hdb, now, [], HISTORY_LOAD_SQL);
        return {asOf: metaOnly.asOf, cutoff: metaOnly.cutoff, results: [[{n: 0, nr: 0}], [], [{n: 0}]] as (Row[] | undefined)[]};
      }
      const hOff = officeStateQuery(hdb, args, now, {archivedTable: true, includeArchivedMode: true});
      if (unfilteredArch && !hOff) {
        const snap = await readSnapshot(hdb, now, [
          hdb.prepare("SELECT value FROM history_status WHERE key = 'explorer_overview_rollup' LIMIT 1").bind(),
          buildHistRowsStmt(hdb),
        ], HISTORY_LOAD_SQL);
        const rawRollup = snap.results[0]?.[0]?.value;
        if (typeof rawRollup === "string") {
          try {
            const parsed = JSON.parse(rawRollup) as {total?: number; notice_type?: {value: string | null; count: number}[]};
            if (typeof parsed?.total === "number") {
              const nr = (parsed.notice_type ?? []).reduce(
                (s, r) => s + (NO_RESPONSE_TYPES.includes(String(r.value ?? "")) ? Number(r.count ?? 0) : 0),
                0,
              );
              return {asOf: snap.asOf, cutoff: snap.cutoff, results: [[{n: parsed.total, nr}], snap.results[1], undefined]};
            }
          } catch { /* fall back to live COUNT(*) */ }
        }
      }
      if (useArchCoveringFacetWindow || hq.fts) {
        const snap = await readSnapshot(hdb, now, [
          buildHistRowsStmt(hdb),
          popStateForFts ? undefined : hOff?.statement,
        ], HISTORY_LOAD_SQL);
        const rawRows = (snap.results[0] ?? []) as Row[];
        const totalN = Number(rawRows[0]?._cand_total ?? 0);
        const totalNr = Number(rawRows[0]?._cand_nr ?? 0);
        const foldedOff = popStateForFts ? [{n: Number(rawRows[0]?._cand_off ?? 0)}] : snap.results[1];
        const cleanRows = rawRows
          .filter(r => r.notice_id != null)
          .map(({_cand_total: _t, _cand_nr: _nr, _cand_off: _o, ...rest}) => rest);
        return {asOf: snap.asOf, cutoff: snap.cutoff, results: [[{n: totalN, nr: totalNr}], cleanRows, foldedOff] as (Row[] | undefined)[]};
      }
      return readSnapshot(hdb, now, [
        hdb.prepare(`SELECT COUNT(*) AS n${noRespSelect} FROM ${facetFrom(hq, args, true)}${histWhere}`).bind(...hq.params),
        buildHistRowsStmt(hdb),
        hOff?.statement,
      ], HISTORY_LOAD_SQL);
    }),
  ]);
  const histSnap = histSnaps[0];
  const earliestCutoff = histSnaps.map(s => s.cutoff).filter((c): c is string => Boolean(c)).sort()[0] ?? histSnap?.cutoff;

  const activeTotal = actSnap.results[0]?.[0]?.n ?? 0;
  const archivedTotal = histSnaps.reduce((sum, s) => sum + Number(s.results[0]?.[0]?.n ?? 0), 0);
  const total = activeTotal + archivedTotal;
  const seenIds = new Set<string>();
  const merged: {row: Row; isArchived: boolean}[] = [];
  for (const r of actSnap.results[1] ?? []) {
    const id = String(r.notice_id ?? "");
    if (id) seenIds.add(id);
    merged.push({row: r, isArchived: false});
  }
  for (const s of histSnaps) {
    for (const r of s.results[1] ?? []) {
      const id = String(r.notice_id ?? "");
      if (id && seenIds.has(id)) continue;
      if (id) seenIds.add(id);
      merged.push({row: r, isArchived: true});
    }
  }
  merged.sort((a, b) => compareEntries(a, b, sort, includePastDeadlines && !includeArchived, nowUtc));
  const results = merged.slice(offset, offset + limit).map(x => summary(x.row, x.isArchived));

  const combinedOfficeCount = (actSnap.results[2]?.[0]?.n ?? 0) + histSnaps.reduce((sum, s) => sum + Number(s.results[2]?.[0]?.n ?? 0), 0);
  const hint = officeStateHint(activeOffice?.state, [{n: combinedOfficeCount}]);
  const noResponse = Number(actSnap.results[0]?.[0]?.nr ?? 0) + histSnaps.reduce((sum, s) => sum + Number(s.results[0]?.[0]?.nr ?? 0), 0);
  const {notes: freshnessNotes, ...freshness} = opportunityFreshness(actSnap.asOf, now, actSnap.incomplete);
  const windowLabel = `${historyWindowYears(historyDb, historyDbOlder)}-year`;
  const notes = [
    `Includes active notices (${activeTotal}) and archived notices (${archivedTotal}${earliestCutoff ? `, archived window since ${earliestCutoff}` : `, ${windowLabel} rolling archive`}).`,
    ...[preWindowNote(args, earliestCutoff, windowLabel)].filter((n): n is string => !!n),
    ...q.notes,
    ...freshnessNotes,
  ];
  const typeNote = noResponseNote(noResponse, total);
  if (typeNote) notes.push(typeNote);
  if (hint) notes.push(hint);
  if (total === 0) {
    const miss = await agencyMissNote(db, [str(args, "agency", 200) ?? ""]);
    if (miss) notes.push(miss.note);
  }
  if (total === 0 && str(args, "keywords") !== undefined && !notes.includes(KEYWORD_AWARDEE_NOTE)) notes.push(KEYWORD_AWARDEE_NOTE);
  if (total === 0) {
    notes.push(`No active or archived notices matched within the ${windowLabel} history window. Try fewer filters, a NAICS prefix, or a wider date range.`);
  }
  const rawNext = offset + results.length < total ? offset + results.length : null;
  const maxArchOffset = Math.max(0, MAX_ARCHIVED_FETCH_WINDOW - limit);
  if (rawNext !== null && rawNext > maxArchOffset) {
    notes.push(`Archived paging stops at offset + limit = ${MAX_ARCHIVED_FETCH_WINDOW.toLocaleString("en-US")}; narrow filters (e.g. posted_from/posted_to, agency, or naics_codes) to inspect older matches.`);
  }
  return {
    total_matches: total,
    active_matches: activeTotal,
    archived_matches: archivedTotal,
    returned: results.length,
    offset,
    next_offset: rawNext !== null && rawNext <= maxArchOffset ? rawNext : null,
    data_as_of: actSnap.asOf,
    ...freshness,
    results,
    notes,
    source: ARCHIVED_SOURCE,
  };
}

/** One token with a digit that could be a solicitation, award or notice number (the Explorer's and alerts' test). */
const SOLICITATION_TOKEN = /^[A-Za-z0-9][A-Za-z0-9/_.-]{2,63}$/;

/** The keywords, when they are a single solicitation-number-like token and no solicitation_number is given. */
function solicitationKeyword(args: Args): string | undefined {
  const kw = typeof args.keywords === "string" ? args.keywords.trim() : "";
  if (!kw || !SOLICITATION_TOKEN.test(kw) || !/\d/.test(kw)) return undefined;
  if (typeof args.solicitation_number === "string" && args.solicitation_number.trim()) return undefined;
  return kw;
}

/** Keywords search titles and descriptions only, so a solicitation number typed as keywords answered "No active
 *  notices matched" (December 2026: N6264927R0010, an open Navy solicitation, and N6247027C0001, Ferrovial's
 *  $39.9M award notice), while the Explorer and saved alerts already read such a token as a solicitation number.
 *  When a single number-like keyword matches nothing, the same question is asked by solicitation number. */
async function withSolicitationKeyword<T extends {total_matches: number; notes: string[]}>(
  args: Args,
  run: (a: Args) => Promise<T>,
): Promise<T> {
  const first = await run(args);
  const kw = solicitationKeyword(args);
  if (!kw || first.total_matches !== 0) return first;
  const bySol: Args = {...args, keywords: undefined, solicitation_number: kw};
  if (bySol.sort === "relevance") delete bySol.sort;
  const second = await run(bySol);
  if (second.total_matches > 0) {
    return {...second, notes: [`No notice has "${kw}" in its title or description, so keywords were read as a solicitation number: these are the notices filed under solicitation number ${kw}.`, ...second.notes]};
  }
  const scope = bool(args, "include_archived") ? "no active or archived notice" : "no active notice";
  const idHint = NOTICE_ID.test(kw) ? ` "${kw}" looks like a notice ID; pass it to get_opportunity as notice_id.` : "";
  const note = `Keywords search notice titles and descriptions, not solicitation or award (contract) numbers, and ${scope} has the solicitation number "${kw}" either (matched with and without dashes). An award notice is filed under its solicitation's number, so a contract number alone is not searchable here; check USAspending or SAM.gov for it.${idHint}`;
  const notes = [...first.notes];
  notes.splice(Math.max(0, notes.length - 1), 0, note);
  return {...first, notes};
}

function checkStateCodes<T extends {total_matches: number}>(args: Args, result: T): T {
  for (const key of ["office_state", "place_of_performance_state"]) {
    const error = unknownStateCodeError(key, args[key], result.total_matches, "notice matching these filters");
    if (error) throw error;
  }
  return result;
}

/** For a keyword search that found fewer than FEW_MATCHES notices: a note naming other spellings from the reviewed
 *  list (keyword-variants.ts), so "cyber security" points to "cybersecurity" instead of silently searching both.
 *  The result's own matches are unchanged. For an active-only search each suggestion's count with the same filters
 *  is given (at most two cheap counts); over the archive the suggestion alone is given. */
async function withSpellingSuggestions<T extends {total_matches: number; notes: string[]}>(
  args: Args,
  result: T,
  count: (a: Args) => Promise<{total_matches: number}>,
): Promise<T> {
  const kw = typeof args.keywords === "string" ? args.keywords : "";
  if (!kw.trim() || result.total_matches >= FEW_MATCHES) return result;
  if (result.notes.some(n => /read as a solicitation number/.test(n))) return result;
  // A suggestion must leave out the same words the keywords do.
  const leftOut = (text: string) => parseFtsQuery(text).excluded.join("\n");
  const suggestions = keywordSuggestions(kw).filter(text => leftOut(text) === leftOut(kw));
  if (!suggestions.length) return result;
  const archived = bool(args, "include_archived");
  const shown: string[] = [];
  for (const [i, text] of suggestions.entries()) {
    if (archived || i >= 2) {
      shown.push(JSON.stringify(text));
      continue;
    }
    try {
      const n = (await count({...args, keywords: text})).total_matches;
      if (n > result.total_matches) shown.push(`${JSON.stringify(text)} (${n.toLocaleString("en-US")} active notice${n === 1 ? "" : "s"} with the same filters)`);
    } catch {
      shown.push(JSON.stringify(text));
    }
  }
  if (!shown.length) return result;
  const note = `Keywords match words as written, and other spellings of these keywords are common. Also try keywords ${shown.join(" or ")}.`;
  const notes = [...result.notes];
  if (result.total_matches === 0) notes.splice(Math.max(0, notes.length - 1), 0, note);
  else notes.push(note);
  return {...result, notes};
}

/** Set on a copy of the arguments when the agency text matches no known department, sub-tier or office name. */
const AGENCY_NOWHERE = Symbol("agency matches no known name");

/** Set on a copy of the arguments when the agency text was turned into the archive's own names. */
const ARCHIVED_AGENCY = Symbol("agency as exact archived names");
function archivedAgencyOf(args: Args): ExactAgency | undefined {
  return (args as {[ARCHIVED_AGENCY]?: ExactAgency})[ARCHIVED_AGENCY];
}

/** Marks args whose agency text matches no current or archived agency name, so the search answers at once with the
 *  closest names instead of scanning every notice for text no notice has (long agency text over the 6-year archive
 *  took about 5-7 s to answer zero). Totals are unchanged: such text matches no notice either way. */
async function withAgencyShortCut(db: Database, args: Args, historyDbs: Database[]): Promise<Args> {
  const agency = str(args, "agency", 200);
  if (agency === undefined || bool(args, "include_earlier_versions")) return args;
  const shards = bool(args, "include_archived") ? historyDbs : [];
  if (await agencyKnownNowhere(db, [agency], shards)) return Object.assign({...args}, {[AGENCY_NOWHERE]: true});
  if (!shards.length || canonicalDepartment(agency) || canonicalSubTier(agency) || parentSubTierForOfficeAgency(agency)) return args;
  try {
    const triples = (await Promise.all(shards.map((h, i) => archivedAgencyTriples(h, i)))).flat();
    const exact = exactArchivedAgency(agency, triples);
    if (exact) return Object.assign({...args}, {[ARCHIVED_AGENCY]: exact});
  } catch { /* the names could not be read: match the text as before */ }
  return args;
}

export async function searchOpportunities(db: Database, args: Args, now = new Date(), historyDb?: Database, historyDbOlder?: Database) {
  const shards = [historyDb, historyDbOlder].filter((d): d is Database => Boolean(d));
  const once = (a: Args) => searchOpportunitiesOnce(db, a, now, historyDb, historyDbOlder);
  const shortArgs = await withAgencyShortCut(db, args, shards);
  const first = checkStateCodes(args, await withSolicitationKeyword(shortArgs, once));
  const result = await withSpellingSuggestions(shortArgs, first, a => once({...a, limit: 1, offset: 0}));
  const results = (result as {results?: Row[]}).results;
  if (Array.isArray(results) && results.some(r => r?.response_deadline_assumed_zone) && Array.isArray(result.notes) && !result.notes.includes(ASSUMED_ZONE_SEARCH_NOTE)) {
    return {...result, notes: [...result.notes, ASSUMED_ZONE_SEARCH_NOTE]};
  }
  return result;
}

export async function summarizeOpportunities(db: Database, args: Args, now = new Date(), historyDb?: Database, historyDbOlder?: Database) {
  const shards = [historyDb, historyDbOlder].filter((d): d is Database => Boolean(d));
  const once = (a: Args) => summarizeOpportunitiesOnce(db, a, now, historyDb, historyDbOlder);
  const shortArgs = await withAgencyShortCut(db, args, shards);
  const first = checkStateCodes(args, await withSolicitationKeyword(shortArgs, once));
  return withSpellingSuggestions(shortArgs, first, once);
}

const numberIn = (column: string, count: number) => `${column} COLLATE NOCASE IN (${Array.from({length: count}, () => "?").join(", ")})`;
/** `numbers`: how many solicitation numbers to list notices of, bound twice after the hit's own; without it, those with the hit's number. */
function oneNoticeCte(table: string, statusTable: string, hit: string, numbers = 0) {
  const sibling = `${numbers ? numberIn("r.solicitation_number", numbers) : "r.solicitation_number = h.solicitation_number COLLATE NOCASE"} AND r.notice_id != h.notice_id`;
  const extraRelated = table === "archived_opportunities" ? ", 'archived_on', archived_on" : "";
  return `WITH h AS MATERIALIZED (${hit})
    SELECT h.*, (SELECT value FROM ${statusTable} WHERE key = 'file_date') AS file_date_json,
      (SELECT value FROM ${statusTable} WHERE key = '${LOADING_KEY}') AS loading_json,
      (SELECT value FROM ${statusTable} WHERE key = '${INCOMPLETE_KEY}') AS incomplete_json,
      CASE WHEN coalesce(h.solicitation_number, '') = '' THEN '[]' ELSE (SELECT json_group_array(json_object(
        'notice_id', notice_id, 'solicitation_number', solicitation_number, 'notice_type', notice_type, 'title', title, 'posted_date', posted_date,
        'posted_at', posted_at, 'response_deadline', response_deadline, 'award_number', award_number,
        'awardee', awardee, 'award_amount', award_amount, 'is_latest', is_latest${extraRelated}))
        FROM (SELECT r.* FROM ${table} r WHERE ${sibling} ORDER BY r.is_latest DESC, r.posted_at DESC LIMIT 20)) END AS related_json,
      CASE WHEN coalesce(h.solicitation_number, '') = '' THEN 0 ELSE (SELECT COUNT(*) FROM ${table} r WHERE ${sibling}) END AS related_total
    FROM (SELECT 1) LEFT JOIN h`;
}

/** Replaces the "newer version" note with an honest one when the only "newer" version was posted in the same second. */
export function applySameSecondVersionNotes(notes: string[], row: Row, siblings: Row[]): string[] {
  const ties = sameSecondVersions(row, siblings);
  if (!ties.length) return [];
  const ids = ties.map(r => r.notice_id as string);
  const others = ids.join(", ");
  if (row.is_latest === 1) {
    notes.unshift(`Another version of this notice (${others}) was posted in the same second (${easternTimestamp(row.posted_at)}). SAM.gov's file does not say which one is newer, so this one is labeled the latest version, but it may be the earlier one. Compare both on SAM.gov; the current version is the one SAM.gov's page shows without a newer version.`);
  } else {
    const newerElsewhere = siblings.some(r => r && r.notice_id !== row.notice_id && r.notice_type === row.notice_type && String(r.posted_at ?? "") > String(row.posted_at));
    if (!newerElsewhere && ties.some(r => r.is_latest === 1)) {
      const i = notes.indexOf(NEWER_VERSION_NOTE);
      if (i >= 0) notes.splice(i, 1);
      notes.unshift(`Another version of this notice (${others}) was posted in the same second (${easternTimestamp(row.posted_at)}) and is labeled the latest version, but SAM.gov's file does not say which one is newer; this one may be the current version. Compare both on SAM.gov.`);
    }
  }
  return ids;
}

/** SQL for an active-table row SAM.gov still shows as active: its archive date (US Eastern) has not come.
 *  SAM.gov archives a notice early on its archive date, but that day's file still lists it. Shared by
 *  search_opportunities, the Explorer and saved alerts so all three leave out the same notices. */
export function notArchivedOnSamClause(now: Date): {sql: string; params: unknown[]} {
  return {sql: "(o.archive_date IS NULL OR o.archive_date > ?)", params: [easternDate(now)]};
}

/** The archive date (YYYY-MM-DD) of an active-table row that is on or past it (US Eastern), else undefined:
 *  SAM.gov has most likely archived it already, though the latest daily file still lists it. */
export function archivedOnSamDate(row: Row, now: Date): string | undefined {
  const date = typeof row.archive_date === "string" ? row.archive_date.slice(0, 10) : "";
  return DATE.test(date) && date <= easternDate(now) ? date : undefined;
}

/** Note for a notice still in the active file on or after its archive date: SAM.gov archives it early that
 *  day (US Eastern), before the next daily file moves it to the archive. */
export function archivedOnSamNote(row: Row, now: Date): string | undefined {
  const date = archivedOnSamDate(row, now);
  if (!date) return undefined;
  return `This notice's archive date is ${date}. SAM.gov archives a notice early on its archive date (US Eastern), so it is most likely archived on SAM.gov now, even though the latest daily file still lists it as active; open the sam.gov link to confirm its status before responding.`;
}

const NEWER_VERSION_NOTE = "A newer version of this notice exists; related_notices entries with latest_version true are current.";

function formatRelatedItem(raw: Row, isArchived: boolean, of: Row) {
  return {
    notice_id: raw.notice_id,
    ...(raw.solicitation_number && !sameNumber(raw.solicitation_number, of.solicitation_number) ? {solicitation_number: raw.solicitation_number} : {}),
    notice_type: raw.notice_type,
    title: raw.title,
    posted_date: raw.posted_date,
    response_deadline: raw.response_deadline,
    ...(raw.notice_type === "Award Notice" ? {award_number: raw.award_number, awardee: raw.awardee, award_amount: raw.award_amount} : {}),
    ...(isArchived ? {archived: true, archived_on: raw.archived_on} : {}),
    latest_version: raw.is_latest === 1,
    link: publicLink(raw.notice_id),
  };
}

const PLACEHOLDER_SOLS = new Set([
  "NONE", "N/A", "NA", "TBD", "TBA", "VARIOUS", "UNKNOWN", "BLANK",
  "(BLANK)", "(NONE)", "(N/A)", "(1)", "0", "0000", "8675309",
]);

function isRealSolicitationNumber(sol: unknown): sol is string {
  if (typeof sol !== "string") return false;
  const trimmed = sol.trim();
  if (!trimmed) return false;
  if (PLACEHOLDER_SOLS.has(trimmed.toUpperCase())) return false;
  return trimmed.replace(/[^A-Za-z0-9]/g, "").length >= 3;
}

function safeJsonParse<T>(raw: unknown, fallback: T): T {
  if (typeof raw !== "string") return fallback;
  try { return JSON.parse(raw) as T; } catch { return fallback; }
}

/** detected_at in UTC. For a change between versions the loader stores the new version's posting time, which
 *  SAM.gov gives in US Eastern with no zone, with a "Z" appended (5 hours off; December 2026). Those are
 *  recognized by matching the version's posting time and converted; an in-place edit stores the load time,
 *  already UTC, and is left alone. */
export function changeDetectedAtUtc(c: Row, postedAtById: Map<string, unknown>): unknown {
  const detected = c.detected_at;
  const posted = typeof c.notice_id === "string" ? postedAtById.get(c.notice_id.toLowerCase()) : undefined;
  if (typeof detected !== "string" || typeof posted !== "string") return detected;
  const wall = /^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(:\d{2})?/.exec(posted.trim());
  if (!wall || detected !== `${wall[1]}T${wall[2]}${wall[3] ?? ":00"}Z`) return detected;
  return easternToUtcIso(posted) ?? detected;
}

function formatChangeRow(c: Row, postedAtById: Map<string, unknown> = new Map()) {
  return {
    ...(c.notice_id ? {notice_id: c.notice_id} : {}),
    detected_date: c.detected_date,
    detected_at: changeDetectedAtUtc(c, postedAtById),
    changed_fields: safeJsonParse<string[]>(c.changed_fields, []),
    old_values: safeJsonParse<Record<string, unknown>>(c.old_values, {}),
    new_values: safeJsonParse<Record<string, unknown>>(c.new_values, {}),
    ...(c.description_diff ? {description_diff: c.description_diff} : {}),
  };
}

function resolveOpportunityAttachmentsFromBundle(
  hasBucket: boolean,
  bundle: RawAttachmentBundle | null,
  noticeId: string,
  opts: {
    attachmentIndex?: number;
    attachmentFilename?: string;
    attachmentOffset: number;
    attachmentMaxChars: number;
  },
) {
  if (!hasBucket) {
    return {hasBucket: false as const, attachments: undefined, attachmentText: undefined};
  }
  if (!bundle) {
    return {hasBucket: true as const, attachments: null, attachmentText: undefined};
  }
  const manifest = buildAttachmentManifest(bundle, noticeId);
  const attachments = {
    total_files: manifest.total_files,
    extracted_at: manifest.extracted_at,
    files: manifest.files,
    skipped: manifest.skipped,
    hint: "Pass attachment_index or attachment_filename (with optional attachment_offset and attachment_max_chars) to read extracted text for a file.",
  };
  let attachmentText;
  if (opts.attachmentIndex !== undefined || opts.attachmentFilename !== undefined) {
    const slice = extractAttachmentFileSlice(
      bundle,
      {index: opts.attachmentIndex, filename: opts.attachmentFilename},
      {offset: opts.attachmentOffset, maxChars: opts.attachmentMaxChars},
    );
    if (!slice) {
      throw new ToolError(
        opts.attachmentIndex !== undefined
          ? `attachment_index ${opts.attachmentIndex} is out of range (this notice has ${manifest.total_files} extracted file${manifest.total_files === 1 ? "" : "s"}).`
          : `No extracted attachment matches filename "${opts.attachmentFilename}". Check attachments.files for available filenames.`,
      );
    }
    attachmentText = slice;
  }
  return {hasBucket: true as const, attachments, attachmentText};
}

function buildAttachmentNotes(
  att: ReturnType<typeof resolveOpportunityAttachmentsFromBundle>,
  freshnessNotes: string[],
  requestedSpecificAttachment: boolean,
  isRecentActive = false,
  bundleError = false,
): string[] {
  if (bundleError) {
    return [
      "Extracted attachments are temporarily unavailable for this notice; try again in a minute or open the sam.gov link for official documents.",
      ...freshnessNotes,
    ];
  }
  const hasExtractedFiles = Boolean(att.attachments && att.attachments.total_files > 0);
  if (hasExtractedFiles) {
    const files = att.attachments?.files ?? [];
    const total = att.attachments!.total_files;
    const list = (fs: typeof files) => fs.slice(0, 5).map(f => f.filename).join("; ") + (fs.length > 5 ? ` and ${fs.length - 5} more` : "");
    const out: string[] = [];
    const empty = files.filter(f => f.status === NO_TEXT_STATUS || f.status === "needs_ocr");
    if (empty.length) {
      out.push(`No text could be extracted from ${empty.length} of ${total} attachment${total === 1 ? "" : "s"} (scanned or image-only pages, fonts with no character map, or forms and portfolios that open only in Adobe Reader): ${list(empty)}. Their content is not in this answer; open the sam.gov link to read them.`);
    }
    const partial = files.filter(f => f.status === PARTLY_UNREADABLE_STATUS || f.status === "ok_ocr_partial" || f.status === "parse_timeout_partial");
    if (partial.length) {
      out.push(`Some pages of ${partial.length} of ${total} attachment${total === 1 ? "" : "s"} have no extracted text (scanned pages that were not OCRed, fonts with no character map, pages that open only in Adobe Reader, or OCR that did not finish; a few may be blank): ${list(partial)}. Compare pdf_pages with the pages in the text, and open the sam.gov link to read the rest.`);
    }
    const noisy = files.filter(f => f.status === OCR_NOISY_STATUS);
    if (noisy.length) {
      out.push(`The OCR text of ${noisy.length} of ${total} attachment${total === 1 ? "" : "s"} reads mostly as drawing or image noise (few real words), so it is unreliable: ${list(noisy)}. Open the sam.gov link to read ${noisy.length === 1 ? "it" : "them"}.`);
    }
    // Files the extractor could not open (old PowerPoint .ppt, damaged or mislabeled files, unsupported types)
    // are listed with an error status and no text; name them too, or the counts above read as complete.
    const unread = files.filter(f => !(f.status === "ok" || f.status.startsWith("ok_") || f.status === NO_TEXT_STATUS ||
      f.status === "needs_ocr" || partial.includes(f)));
    if (unread.length) {
      out.push(`${unread.length} of ${total} attachment${total === 1 ? " was" : "s were"} not read at all (a file type the extractor does not read, such as old PowerPoint (.ppt), CAD or schema files, or a damaged or password-protected file; each status says why): ${list(unread)}. Their content is not in this answer; open the sam.gov link to read them.`);
    }
    // Files that were never extracted must be named too, or the bundle reads as complete.
    const skipped = (Array.isArray(att.attachments?.skipped) ? att.attachments!.skipped : [])
      .filter((s): s is Record<string, unknown> => Boolean(s) && typeof s === "object");
    const remaining = skipped
      .filter(s => s.status === "notice_time_capped")
      .reduce((n, s) => n + (typeof s.remaining_links === "number" ? s.remaining_links : 0), 0);
    if (remaining > 0) {
      out.push(`Extraction of this notice's attachments stopped at the time limit: ${remaining} more attachment link${remaining === 1 ? " was" : "s were"} not read yet (later runs continue from where this one stopped while the notice is active). Their content is not in this answer; open the sam.gov link to read them.`);
    }
    const skippedFiles = skipped.filter(s => s.status !== "notice_time_capped");
    if (skippedFiles.length) {
      const names = skippedFiles.map(s => (typeof s.filename === "string" && s.filename) ||
        (typeof s.url_idx === "number" ? `attachment link ${s.url_idx + 1}` : "unnamed file"));
      out.push(`${skippedFiles.length} attachment${skippedFiles.length === 1 ? "" : "s"} could not be extracted (${names.slice(0, 5).join("; ")}${names.length > 5 ? ` and ${names.length - 5} more` : ""}; see attachments.skipped for each reason); open the sam.gov link to read ${skippedFiles.length === 1 ? "it" : "them"}.`);
      const transient = skippedFiles.filter(s => typeof s.status === "string" && s.status.startsWith("transient_")).length;
      if (transient) out.push(`${transient} of these failed to download or extract for a temporary reason (status transient_...); they are retried on later runs while the notice is active.`);
    }
    return [...out, ...freshnessNotes];
  }
  if (att.hasBucket && att.attachments) {
    // A bundle exists but every file was skipped (login-restricted, oversized, unsupported, ...).
    const skippedCount = Array.isArray(att.attachments.skipped) ? att.attachments.skipped.length : 0;
    return [
      skippedCount > 0
        ? `This notice's ${skippedCount} attachment${skippedCount === 1 ? " was" : "s were"} found but none could be extracted (see attachments.skipped for each reason, e.g. login-restricted, oversized or unsupported files); open the sam.gov link for official documents.`
        : "No extracted attachment text is available for this notice; open the sam.gov link for official documents.",
      ...freshnessNotes,
    ];
  }
  if (att.hasBucket && !att.attachments) {
    if (isRecentActive) {
      return [
        "No extracted attachments are available for this notice (it may have no attachments, be newly posted, or host files on an external portal such as PIEE/NECO/DIBBS or behind Login.gov/CUI restrictions); open the sam.gov link for official documents.",
        ...freshnessNotes,
      ];
    }
    return [
      "Extracted attachments are kept for active notices in a rolling 90-day window; open the sam.gov link for original files.",
      ...freshnessNotes,
    ];
  }
  return ["Attachments and amendment documents are not included; open the sam.gov link for them.", ...freshnessNotes];
}

function isWithin90Days(postedAt: string | null | undefined, now: Date): boolean {
  if (!postedAt) return false;
  const t = Date.parse(postedAt);
  return Number.isFinite(t) && (now.getTime() - t) <= 92 * 86_400_000;
}

const NOTICE_BATCHES: BatchSpec[] = [
  {listKey: "notice_ids", singleKey: "notice_id", max: MAX_BATCH_NOTICES, what: "notice"},
  {listKey: "solicitation_numbers", singleKey: "solicitation_number", max: MAX_BATCH_NOTICES, what: "solicitation number"},
];
const ATTACHMENT_ARGS = ["attachment_index", "attachment_filename", "attachment_offset", "attachment_max_chars"];
export const ARCHIVED_NOTICE_DOWN = "The 6-year archive of older SAM.gov notices is temporarily unavailable, so this notice can't be looked up there right now. Active notices still work.";
/** Cuts each description edit in a notice answer (tool or Explorer) down to the words that changed. */
export function trimChangeHistory(answer: Row): Row {
  const history = answer.revision_history as Row[] | undefined;
  const edited = history?.filter(c => typeof c.description_diff === "string") ?? [];
  if (!edited.length) return answer;
  const length = (v: Row | undefined) => typeof v?.description_length === "number" ? v.description_length : undefined;
  const texts = changedWords(edited.map(c => ({
    diff: c.description_diff, oldLength: length(c.old_values), newLength: length(c.new_values),
  })), answer.description);
  const byChange = new Map(edited.map((c, i) => [c, texts[i]]));
  return {...answer, revision_history: history!.map(c => byChange.has(c) ? {...c, description_diff: byChange.get(c)} : c)};
}

/** get_opportunity as the tool runs it: one notice, or up to MAX_BATCH_NOTICES in one call (no attachment text). */
export async function getOpportunities(db: Database, args: Args, now = new Date(), historyDb?: Database, historyDbOlder?: Database, attachmentsR2?: AttachmentsBucket): Promise<Row> {
  const batch = batchRequest(args, NOTICE_BATCHES);
  if (!batch) return trimChangeHistory(await getOpportunity(db, args, now, historyDb, historyDbOlder, attachmentsR2) as Row);
  const used = ATTACHMENT_ARGS.filter(k => args[k] !== undefined && args[k] !== null);
  if (used.length) throw new ToolError(`${used.join(", ")} ${used.length === 1 ? "works" : "work"} with one notice only. Read attachment text with a single notice_id call.`);
  // A notice only the archive could answer reports its own error while the archive is down; the others still answer.
  let archiveDown = false;
  const lookUp = async (one: Args): Promise<Row> => {
    const run = async () => trimChangeHistory(await getOpportunity(db, one, now, historyDb, historyDbOlder, attachmentsR2) as Row);
    try {
      return await run().catch(async error => {
        if (!(error instanceof HistoryOriginError) || !originUnreachable(error)) throw error;
        await new Promise(resolve => setTimeout(resolve, 300));
        return run();
      });
    } catch (error) {
      if (!(error instanceof HistoryOriginError)) throw error;
      archiveDown = true;
      throw new ToolError(ARCHIVED_NOTICE_DOWN);
    }
  };
  const answer = await runBatch(args, batch, lookUp, r => r.found === true);
  // incomplete keeps the answer out of the answer cache.
  return archiveDown ? {...answer, incomplete: true} : answer;
}
export async function getOpportunity(
  db: Database,
  args: Args,
  now = new Date(),
  historyDb?: Database,
  historyDbOlder?: Database,
  attachmentsR2?: AttachmentsBucket,
) {
  unknownKeys(args, ["notice_id", "solicitation_number", "attachment_index", "attachment_filename", "attachment_offset", "attachment_max_chars"]);
  const id = str(args, "notice_id", 32);
  const sol = str(args, "solicitation_number", 100);
  const attachmentIndex = args.attachment_index === undefined || args.attachment_index === null
    ? undefined
    : int(args, "attachment_index", 0, 0, 10_000);
  const attachmentFilename = str(args, "attachment_filename", 300);
  if (attachmentIndex !== undefined && attachmentFilename !== undefined) {
    throw new ToolError("Pass either attachment_index or attachment_filename, not both.");
  }
  const attachmentOffset = int(args, "attachment_offset", 0, 0, 10_000_000);
  const attachmentMaxChars = int(args, "attachment_max_chars", DEFAULT_MCP_ATTACHMENT_MAX_CHARS, 100, MAX_MCP_ATTACHMENT_MAX_CHARS);
  const attachmentOpts = {attachmentIndex, attachmentFilename, attachmentOffset, attachmentMaxChars};
  const requestedSpecificAttachment = attachmentIndex !== undefined || attachmentFilename !== undefined;
  const hasExplicitAttachmentSlice = (args.attachment_offset !== undefined && args.attachment_offset !== null)
    || (args.attachment_max_chars !== undefined && args.attachment_max_chars !== null);
  if (!requestedSpecificAttachment && hasExplicitAttachmentSlice) {
    throw new ToolError("attachment_offset and attachment_max_chars require attachment_index or attachment_filename.");
  }
  const hasBucket = Boolean(attachmentsR2);
  let activeHit: string, histHit: string, hitParams: unknown[];
  const asked = id === undefined && sol !== undefined ? numberAsked(sol) : undefined;
  const numbers = asked?.endings ? asked.match.length : 0;
  if (id !== undefined) {
    if (!NOTICE_ID.test(id)) throw new ToolError("notice_id must be the 32-character hexadecimal notice ID from SAM.gov.");
    activeHit = "SELECT * FROM opportunities WHERE notice_id = ?";
    histHit = "SELECT * FROM archived_opportunities WHERE notice_id = ?";
    hitParams = [id.toLowerCase()];
  } else if (asked) {
    // Prefer the solicitation (or other current notice) over the award
    // notices and justifications that share its number.
    const awardFirst = `notice_type IN (${NO_RESPONSE_TYPES.map(() => "?").join(", ")})`;
    // The number as typed first, then its other spellings, with and without dashes, as search_opportunities reads it. One
    // typed without an ending such as _1 is also that of the notices with one, and the newest of them all is opened.
    const {match, others} = asked;
    const hit = (table: string) => `SELECT * FROM ${table} WHERE ${numbers ? numberIn("solicitation_number", match.length) : solicitationMatchSql("solicitation_number", match.length)} ORDER BY `
      + (others.length ? `(${numberIn("solicitation_number", others.length)} AND EXISTS (SELECT 1 FROM ${table} WHERE solicitation_number = ? COLLATE NOCASE)), ` : "")
      + `is_latest DESC, ${awardFirst}, posted_at DESC LIMIT 1`;
    [activeHit, histHit] = [hit("opportunities"), hit("archived_opportunities")];
    hitParams = [...match, ...(others.length ? [...others, asked.typed] : []), ...NO_RESPONSE_TYPES, ...(numbers ? [...match, ...match] : [])];
  } else {
    throw new ToolError("Pass notice_id or solicitation_number.");
  }

  // When notice_id is already known, fetch R2 attachments in parallel with D1 so R2 adds ~0 ms.
  const earlyBundlePromise = (id !== undefined && attachmentsR2)
    ? fetchAttachmentBundle(attachmentsR2, id.toLowerCase(), {throwOnError: true})
    : undefined;
  // Attach a no-op rejection handler immediately so a fast R2 failure never fires
  // an unhandledRejection while D1/origin-host queries are still in flight.
  earlyBundlePromise?.catch(() => {});

  if (!historyDb) {
    const [row] = (await db.prepare(oneNoticeCte("opportunities", "load_status", activeHit, numbers)).bind(...hitParams).all<Row>()).results;
    if (loadingMarkerFresh(row?.loading_json, now)) throw new ToolError(REFRESHING);
    const asOf = row?.file_date_json ? JSON.parse(row.file_date_json) : null;
    const {notes: freshnessNotes, ...freshness} = opportunityFreshness(asOf, now, row?.incomplete_json);
    if (!row?.notice_id || (asked?.exact && isOther(asked, row))) {
      earlyBundlePromise?.catch(() => {});
      return {
        found: false,
        data_as_of: asOf,
        ...freshness,
        notes: freshnessNotes,
        message: "No active notice matches. It may be archived, removed, or newer than the latest daily file. Check sam.gov directly.",
        ...(id ? {link: publicLink(id.toLowerCase())} : {}),
      };
    }
    const related = (JSON.parse(row.related_json) as Row[]).map(r => formatRelatedItem(r, false, row));
    const relatedTotal: number = row.related_total;
    let bundle: RawAttachmentBundle | null = null;
    let bundleError = false;
    try {
      bundle = earlyBundlePromise
        ? await earlyBundlePromise
        : (attachmentsR2 ? await fetchAttachmentBundle(attachmentsR2, row.notice_id, {throwOnError: true}) : null);
    } catch {
      bundleError = true;
    }
    if (bundleError && requestedSpecificAttachment) {
      throw new ToolError("Attachments are temporarily unavailable. Try again in a minute or open the sam.gov link for official documents.");
    }
    const att = resolveOpportunityAttachmentsFromBundle(hasBucket, bundle, row.notice_id, attachmentOpts);
    const notes = buildAttachmentNotes(att, freshnessNotes, requestedSpecificAttachment, isWithin90Days(row.posted_at, now), bundleError);
    notes.unshift(...sharedNumberNote(asked, row, JSON.parse(row.related_json) as Row[], false, relatedTotal > related.length));
    if (requestedSpecificAttachment && att.attachmentText) {
      if (attachmentOffset >= att.attachmentText.total_chars && att.attachmentText.total_chars > 0) {
        notes.push(`attachment_offset (${attachmentOffset}) is at or past the end of this file (${att.attachmentText.total_chars} characters).`);
      }
      return {
        found: true,
        data_as_of: asOf,
        ...freshness,
        notice_id: row.notice_id,
        title: row.title,
        solicitation_number: row.solicitation_number,
        links: {sam_gov: publicLink(row.notice_id), additional_info: row.additional_info_link},
        attachments_summary: {
          total_files: att.attachments?.total_files ?? 0,
          extracted_at: att.attachments?.extracted_at ?? null,
        },
        attachment_text: att.attachmentText,
        notes,
        source: SOURCE,
      };
    }
    if (row.is_latest === 0) notes.unshift(NEWER_VERSION_NOTE);
    const archivedToday = archivedOnSamNote(row, now);
    if (archivedToday) notes.unshift(archivedToday);
    const sameSecond = applySameSecondVersionNotes(notes, row, (JSON.parse(row.related_json) as Row[]).filter(r => sameNumber(r.solicitation_number, row.solicitation_number)));
    const zoneNote = zonelessDeadlineNote(row);
    if (zoneNote) notes.push(zoneNote);
    if (relatedTotal > related.length) notes.push(`${relatedTotal} other notices share this solicitation number; ${related.length} are listed.`);
    const contact = (prefix: string) => {
      const c = {title: row[`${prefix}_title`], name: row[`${prefix}_name`], email: row[`${prefix}_email`], phone: row[`${prefix}_phone`], fax: row[`${prefix}_fax`]};
      return Object.values(c).some(v => v) ? c : undefined;
    };
    return {
      found: true,
      data_as_of: asOf,
      ...freshness,
      notice_id: row.notice_id,
      title: row.title,
      solicitation_number: row.solicitation_number,
      notice_type: row.notice_type,
      original_notice_type: row.base_type,
      latest_version: row.is_latest === 1,
      ...(sameSecond.length ? {same_second_versions: sameSecond} : {}),
      posted_at: easternTimestamp(row.posted_at),
      response_deadline: row.response_deadline,
      response_deadline_assumed_zone: assumedDeadlineZone(row),
      archive_date: row.archive_date,
      agency: {
        department: row.department, sub_tier: row.sub_tier, office: row.office, cgac: row.cgac,
        fpds_code: row.fpds_code, aac_code: row.aac_code,
        office_location: {city: row.office_city, state: row.office_state, zip: row.office_zip, country: row.office_country},
      },
      naics_code: row.naics_code,
      ...naicsFields(row.naics_code),
      psc_code: row.psc_code,
      set_aside: row.set_aside_code ? {code: row.set_aside_code, name: row.set_aside} : null,
      place_of_performance: place(row) ?? null,
      award: award(row) ?? null,
      contacts: [contact("primary_contact"), contact("secondary_contact")].filter(Boolean),
      description: row.description,
      links: {sam_gov: publicLink(row.notice_id), additional_info: row.additional_info_link},
      related_notices: related,
      ...(att.hasBucket ? {attachments: att.attachments} : {}),
      ...(att.attachmentText ? {attachment_text: att.attachmentText} : {}),
      notes,
      source: SOURCE,
    };
  }

  // For notice_id lookups, check fast local active D1 first (~15ms): active and archived are
  // disjoint, so an active hit skips the wasted archived_opportunities notice_id lookup and
  // collapses all historyDb work (archived siblings + notice/solicitation changes) into ONE
  // single Origin round-trip instead of 2 sequential WAN hops.
  const changeStmt = id !== undefined
    ? historyDb.prepare("SELECT * FROM opportunity_changes WHERE notice_id = ? ORDER BY detected_date DESC, id DESC LIMIT 50").bind(id.toLowerCase())
    : undefined;

  let activeRes: {results: Row[]};
  let histSettled: PromiseSettledResult<[{results: Row[]}, {results: Row[]}]>;
  let olderSettled: PromiseSettledResult<{results: Row[]} | null>;
  let skipHistHop1 = false;

  if (id !== undefined) {
    try {
      activeRes = await db.prepare(oneNoticeCte("opportunities", "load_status", activeHit, numbers)).bind(...hitParams).all<Row>();
    } catch (err) {
      earlyBundlePromise?.catch(() => {});
      throw err;
    }
    if (activeRes.results[0]?.notice_id) {
      skipHistHop1 = true;
      histSettled = {status: "fulfilled", value: [{results: []}, {results: []}]};
      olderSettled = {status: "fulfilled", value: null};
    } else {
      [histSettled, olderSettled] = await Promise.allSettled([
        changeStmt
          ? (historyDb.batch
              ? historyDb.batch([historyDb.prepare(oneNoticeCte("archived_opportunities", "history_status", histHit, numbers)).bind(...hitParams), changeStmt]) as Promise<[{results: Row[]}, {results: Row[]}]>
              : Promise.all([historyDb.prepare(oneNoticeCte("archived_opportunities", "history_status", histHit, numbers)).bind(...hitParams).all<Row>(), changeStmt.all<Row>()]))
          : historyDb.prepare(oneNoticeCte("archived_opportunities", "history_status", histHit, numbers)).bind(...hitParams).all<Row>().then(r => [r, {results: [] as Row[]}] as [{results: Row[]}, {results: Row[]}]),
        historyDbOlder
          ? historyDbOlder.prepare(oneNoticeCte("archived_opportunities", "history_status", histHit, numbers)).bind(...hitParams).all<Row>()
          : Promise.resolve(null),
      ]);
    }
  } else {
    const [activeSettled, hs, os] = await Promise.allSettled([
      db.prepare(oneNoticeCte("opportunities", "load_status", activeHit, numbers)).bind(...hitParams).all<Row>(),
      historyDb.prepare(oneNoticeCte("archived_opportunities", "history_status", histHit, numbers)).bind(...hitParams).all<Row>().then(r => [r, {results: [] as Row[]}] as [{results: Row[]}, {results: Row[]}]),
      historyDbOlder
        ? historyDbOlder.prepare(oneNoticeCte("archived_opportunities", "history_status", histHit, numbers)).bind(...hitParams).all<Row>()
        : Promise.resolve(null),
    ]);
    if (activeSettled.status === "rejected") {
      earlyBundlePromise?.catch(() => {});
      throw activeSettled.reason;
    }
    activeRes = activeSettled.value;
    histSettled = hs;
    olderSettled = os;
  }
  const histBatch = histSettled.status === "fulfilled" ? histSettled.value : null;
  const olderRes = olderSettled.status === "fulfilled" ? olderSettled.value : null;
  let degradedShards = (histSettled.status === "rejected" ? 1 : 0) + (olderSettled.status === "rejected" ? 1 : 0);

  let actRow = activeRes.results[0];
  let histRow = histBatch?.[0]?.results?.[0];
  let olderRow = olderRes?.results?.[0];
  // What was found with the number, for the list of notices that share it, whether or not it is the answer.
  const [actHit, histFound, olderFound] = [actRow, histRow, olderRow];
  if (asked) {
    // A notice filed under the number as typed, active or archived, is the answer; one filed under another
    // spelling of it only when there is none, and one with another ending never when an ending was typed.
    if (asked.exact || [actRow, histRow, olderRow].some(r => r?.notice_id && sameNumber(r.solicitation_number, asked.typed))) {
      const keep = <T extends Row | undefined>(r: T): T => !r?.notice_id || !isOther(asked, r) ? r : {...r, notice_id: null};
      [actRow, histRow, olderRow] = [keep(actRow), keep(histRow), keep(olderRow)];
    }
  }
  let changeRows = (histBatch?.[1]?.results ?? []) as Row[];
  // If active missed and an archive shard failed, propagate the archive error rather than returning a false not-found.
  if (!actRow?.notice_id && !histRow?.notice_id && !olderRow?.notice_id) {
    earlyBundlePromise?.catch(() => {});
    if (histSettled.status === "rejected") throw histSettled.reason;
    if (olderSettled.status === "rejected") throw olderSettled.reason;
  }
  if (loadingMarkerFresh(actRow?.loading_json, now) || loadingMarkerFresh(histRow?.loading_json, now) || loadingMarkerFresh(olderRow?.loading_json, now)) {
    earlyBundlePromise?.catch(() => {});
    throw new ToolError(REFRESHING);
  }

  const asOf = actRow?.file_date_json
    ? JSON.parse(actRow.file_date_json)
    : (histRow?.file_date_json ? JSON.parse(histRow.file_date_json) : (olderRow?.file_date_json ? JSON.parse(olderRow.file_date_json) : null));
  const {notes: freshnessNotes, ...freshness} = opportunityFreshness(asOf, now, actRow?.incomplete_json);

  // Pick best archived candidate across history shards (prefer latest_version, solicitation over award/J&A, then newest posted_at)
  const archCandidates = [histRow, olderRow].filter((r): r is Row => Boolean(r?.notice_id));
  archCandidates.sort((a, b) => {
    if ((b.is_latest ?? 0) !== (a.is_latest ?? 0)) return (b.is_latest ?? 0) - (a.is_latest ?? 0);
    const aNoResp = NO_RESPONSE_TYPES.includes(a.notice_type) ? 1 : 0;
    const bNoResp = NO_RESPONSE_TYPES.includes(b.notice_type) ? 1 : 0;
    if (aNoResp !== bNoResp) return aNoResp - bNoResp;
    return String(b.posted_at ?? "").localeCompare(String(a.posted_at ?? ""));
  });
  const bestArchRow = archCandidates[0];
  const isArchived = !actRow?.notice_id && !!bestArchRow?.notice_id;
  const row = actRow?.notice_id ? actRow : bestArchRow;
  const windowYears = historyWindowYears(historyDb, historyDbOlder);

  if (!row?.notice_id) {
    earlyBundlePromise?.catch(() => {});
    return {
      found: false,
      data_as_of: asOf,
      ...freshness,
      notes: freshnessNotes,
      message: `No active or archived notice within the ${windowYears}-year history window matches. It may be older than ${windowYears} years, removed, or newer than the latest daily file. Check sam.gov directly.`,
      ...(id ? {link: publicLink(id.toLowerCase())} : {}),
    };
  }

  // Collect cross-DB siblings sharing the same solicitation number across active + all archive shards
  let activeSiblings: Row[] = actRow?.notice_id ? JSON.parse(actRow.related_json) : [];
  let activeSibTotal: number = actRow?.notice_id ? actRow.related_total : 0;
  if (numbers && !actRow?.notice_id && actHit?.notice_id) {
    activeSiblings = [actHit, ...JSON.parse(actHit.related_json) as Row[]].filter(r => r.notice_id !== row.notice_id);
    activeSibTotal = Number(actHit.related_total) + 1;
  }

  const collectArchShard = async (shardDb: Database | undefined, shardHit: Row | undefined): Promise<{rows: Row[]; total: number}> => {
    if (!shardDb) return {rows: [], total: 0};
    if (shardHit?.notice_id) {
      let rows = JSON.parse(shardHit.related_json) as Row[];
      let total = Number(shardHit.related_total ?? 0);
      if (shardHit.notice_id !== row.notice_id) {
        rows = [shardHit, ...rows.filter(r => r.notice_id !== row.notice_id)];
        total += 1;
      }
      return {rows, total};
    }
    if (id !== undefined && row.solicitation_number) {
      const {results: extra} = await shardDb.prepare(
        `SELECT notice_id, notice_type, title, posted_date, posted_at, response_deadline, award_number, awardee, award_amount, is_latest, archived_on,
           COUNT(*) OVER () AS _tot
         FROM archived_opportunities WHERE solicitation_number = ? COLLATE NOCASE AND notice_id != ?
         ORDER BY is_latest DESC, posted_at DESC LIMIT 20`
      ).bind(row.solicitation_number, row.notice_id).all<Row>();
      return {rows: extra, total: Number(extra[0]?._tot ?? 0)};
    }
    return {rows: [], total: 0};
  };

  // Kick off R2 attachment fetch as soon as notice_id is resolved (already in flight when looked up by notice_id),
  // skipping archived notices which never have active R2 attachment bundles.
  const bundlePromise = earlyBundlePromise
    ?? (!isArchived && attachmentsR2 ? fetchAttachmentBundle(attachmentsR2, row.notice_id, {throwOnError: true}) : Promise.resolve(null));

  const canScopeBySol = isRealSolicitationNumber(row.solicitation_number) && row.notice_type !== "Award Notice";
  const scopeAgency = (typeof row.sub_tier === "string" && row.sub_tier.trim())
    ? row.sub_tier
    : (typeof row.department === "string" ? row.department : "");

  // Batch Hop-2 historyDb queries (sibling lookup + solicitation-scoped changes) into a single
  // round-trip when both need to hit historyDb, and omit the redundant notice_id branch already
  // fetched in Hop 1 when looked up by notice_id.
  const runHistHop2 = async (): Promise<{sib: {rows: Row[]; total: number}; changes: Row[] | null}> => {
    if (histSettled.status !== "fulfilled") return {sib: {rows: [], total: 0}, changes: null};
    const needSibQuery = !histRow?.notice_id && id !== undefined && Boolean(row.solicitation_number);
    const sibStmt = needSibQuery
      ? historyDb.prepare(
          `SELECT notice_id, notice_type, title, posted_date, posted_at, response_deadline, award_number, awardee, award_amount, is_latest, archived_on,
             COUNT(*) OVER () AS _tot
           FROM archived_opportunities WHERE solicitation_number = ? COLLATE NOCASE AND notice_id != ?
           ORDER BY is_latest DESC, posted_at DESC LIMIT 20`
        ).bind(row.solicitation_number, row.notice_id)
      : undefined;
    const solChangeStmt = canScopeBySol
      ? (id !== undefined && !skipHistHop1
          ? historyDb.prepare(
              `SELECT * FROM opportunity_changes
               WHERE solicitation_number = ? COLLATE NOCASE
                 AND COALESCE(NULLIF(sub_tier, ''), department, '') = ?
                 AND notice_id != ?
               ORDER BY detected_date DESC, id DESC LIMIT 50`
            ).bind(row.solicitation_number, scopeAgency, row.notice_id)
          : historyDb.prepare(
              `SELECT * FROM (
                 SELECT * FROM opportunity_changes WHERE notice_id = ?
                 UNION
                 SELECT * FROM opportunity_changes
                 WHERE solicitation_number = ? COLLATE NOCASE
                   AND COALESCE(NULLIF(sub_tier, ''), department, '') = ?
               )
               ORDER BY detected_date DESC, id DESC LIMIT 50`
            ).bind(row.notice_id, row.solicitation_number, scopeAgency))
      : (sol !== undefined || skipHistHop1
          ? historyDb.prepare("SELECT * FROM opportunity_changes WHERE notice_id = ? ORDER BY detected_date DESC, id DESC LIMIT 50").bind(row.notice_id)
          : undefined);

    if (sibStmt && solChangeStmt) {
      const [sibRes, chgRes] = historyDb.batch
        ? await historyDb.batch([sibStmt, solChangeStmt])
        : await Promise.all([sibStmt.all<Row>(), solChangeStmt.all<Row>()]);
      const extra = (sibRes?.results ?? []) as Row[];
      return {sib: {rows: extra, total: Number(extra[0]?._tot ?? 0)}, changes: (chgRes?.results ?? []) as Row[]};
    }
    const [sib, changes] = await Promise.all([
      sibStmt
        ? sibStmt.all<Row>().then(({results: extra}) => ({rows: extra, total: Number(extra[0]?._tot ?? 0)}))
        : collectArchShard(historyDb, numbers ? histFound : histRow),
      solChangeStmt
        ? solChangeStmt.all<Row>().then(r => r.results as Row[])
        : Promise.resolve(null),
    ]);
    return {sib, changes};
  };

  const [activeExtraRes, histHop2Res, olderSibRes, bundleSettled] = await Promise.allSettled([
    (id !== undefined && row.solicitation_number && isArchived && !actRow?.notice_id)
      ? db.prepare(
          `SELECT notice_id, notice_type, title, posted_date, posted_at, response_deadline, award_number, awardee, award_amount, is_latest,
             COUNT(*) OVER () AS _tot
           FROM opportunities WHERE solicitation_number = ? COLLATE NOCASE AND notice_id != ?
           ORDER BY is_latest DESC, posted_at DESC LIMIT 20`
        ).bind(row.solicitation_number, row.notice_id).all<Row>()
      : Promise.resolve(null),
    runHistHop2(),
    olderSettled.status === "fulfilled" ? collectArchShard(historyDbOlder, numbers ? olderFound : olderRow) : Promise.resolve({rows: [] as Row[], total: 0}),
    bundlePromise,
  ]);
  const activeExtra = activeExtraRes.status === "fulfilled" ? activeExtraRes.value : null;
  const histSib = histHop2Res.status === "fulfilled" ? histHop2Res.value.sib : {rows: [] as Row[], total: 0};
  const olderSib = olderSibRes.status === "fulfilled" ? olderSibRes.value : {rows: [] as Row[], total: 0};
  if (activeExtraRes.status === "rejected" || histHop2Res.status === "rejected" || olderSibRes.status === "rejected") {
    degradedShards += 1;
  }
  const solChangeRows = histHop2Res.status === "fulfilled" ? histHop2Res.value.changes : null;
  if (solChangeRows) {
    if (changeRows.length === 0) {
      changeRows = solChangeRows;
    } else {
      const seenChangeIds = new Set<number>();
      const mergedChanges: Row[] = [];
      for (const c of [...solChangeRows, ...changeRows]) {
        const cid = Number(c.id);
        if (Number.isFinite(cid) && seenChangeIds.has(cid)) continue;
        if (Number.isFinite(cid)) seenChangeIds.add(cid);
        mergedChanges.push(c);
      }
      mergedChanges.sort((a, b) =>
        String(b.detected_date ?? "").localeCompare(String(a.detected_date ?? "")) ||
        (Number(b.id ?? 0) - Number(a.id ?? 0))
      );
      changeRows = mergedChanges.slice(0, 50);
    }
  }
  const bundleError = bundleSettled.status === "rejected";
  const bundle = bundleSettled.status === "fulfilled" ? bundleSettled.value : null;
  if (bundleError && requestedSpecificAttachment) {
    throw new ToolError("Attachments are temporarily unavailable. Try again in a minute or open the sam.gov link for official documents.");
  }
  if (activeExtra) {
    activeSiblings = activeExtra.results;
    activeSibTotal = Number(activeExtra.results[0]?._tot ?? 0);
  }
  const seenArchIds = new Set<string>();
  const archivedSiblings: Row[] = [];
  for (const r of [...histSib.rows, ...olderSib.rows]) {
    if (r.notice_id && r.notice_id !== row.notice_id && !seenArchIds.has(r.notice_id)) {
      seenArchIds.add(r.notice_id);
      archivedSiblings.push(r);
    }
  }
  const archivedSibTotal = histSib.total + olderSib.total;

  // Posting times of the notices the change rows belong to, to put version-change times in UTC.
  const postedAtById = new Map<string, unknown>();
  for (const r of [row, ...activeSiblings, ...archivedSiblings, ...histSib.rows, ...olderSib.rows]) {
    if (r && typeof r.notice_id === "string" && r.posted_at) postedAtById.set(r.notice_id.toLowerCase(), r.posted_at);
  }
  const missingPosted = [...new Set(changeRows.map(c => String(c.notice_id ?? "").toLowerCase()).filter(n => n && !postedAtById.has(n)))];
  if (missingPosted.length) {
    const marks = missingPosted.map(() => "?").join(", ");
    const lookups = await Promise.allSettled([
      db.prepare(`SELECT notice_id, posted_at FROM opportunities WHERE notice_id IN (${marks})`).bind(...missingPosted).all<Row>(),
      historyDb ? historyDb.prepare(`SELECT notice_id, posted_at FROM archived_opportunities WHERE notice_id IN (${marks})`).bind(...missingPosted).all<Row>() : Promise.resolve(null),
      historyDbOlder ? historyDbOlder.prepare(`SELECT notice_id, posted_at FROM archived_opportunities WHERE notice_id IN (${marks})`).bind(...missingPosted).all<Row>() : Promise.resolve(null),
    ]);
    for (const res of lookups) {
      if (res.status !== "fulfilled" || !res.value) continue;
      for (const r of res.value.results ?? []) if (r.notice_id && r.posted_at) postedAtById.set(String(r.notice_id).toLowerCase(), r.posted_at);
    }
  }
  const revisionHistory = changeRows.map(c => formatChangeRow(c, postedAtById));

  const combinedRaw = [
    ...activeSiblings.map(r => ({r, arch: false})),
    ...archivedSiblings.map(r => ({r, arch: true})),
  ].sort((a, b) => {
    if ((b.r.is_latest ?? 0) !== (a.r.is_latest ?? 0)) return (b.r.is_latest ?? 0) - (a.r.is_latest ?? 0);
    if (a.arch !== b.arch) return a.arch ? 1 : -1;
    return String(b.r.posted_at ?? b.r.posted_date ?? "").localeCompare(String(a.r.posted_at ?? a.r.posted_date ?? ""));
  });
  const related = combinedRaw.slice(0, 20).map(x => formatRelatedItem(x.r, x.arch, row));
  const relatedTotal = activeSibTotal + archivedSibTotal;

  const att = resolveOpportunityAttachmentsFromBundle(hasBucket, bundle, row.notice_id, attachmentOpts);
  const notes = buildAttachmentNotes(att, freshnessNotes, requestedSpecificAttachment, !isArchived && isWithin90Days(row.posted_at, now), bundleError);
  notes.unshift(...sharedNumberNote(asked, row, combinedRaw.map(x => x.r), isArchived, relatedTotal > combinedRaw.length));
  if (requestedSpecificAttachment && att.attachmentText) {
    if (attachmentOffset >= att.attachmentText.total_chars && att.attachmentText.total_chars > 0) {
      notes.push(`attachment_offset (${attachmentOffset}) is at or past the end of this file (${att.attachmentText.total_chars} characters).`);
    }
    return {
      found: true,
      ...(isArchived ? {archived: true, archived_on: row.archived_on, archive_source_file: row.source_file} : {}),
      data_as_of: asOf,
      ...freshness,
      notice_id: row.notice_id,
      title: row.title,
      solicitation_number: row.solicitation_number,
      links: {sam_gov: publicLink(row.notice_id), additional_info: row.additional_info_link},
      attachments_summary: {
        total_files: att.attachments?.total_files ?? 0,
        extracted_at: att.attachments?.extracted_at ?? null,
      },
      attachment_text: att.attachmentText,
      notes,
      source: isArchived || archivedSibTotal > 0 || revisionHistory.length > 0 ? ARCHIVED_SOURCE : SOURCE,
    };
  }
  if (isArchived) {
    notes.unshift(`This notice is archived on SAM.gov (archived ${row.archived_on}).`);
  }
  if (row.is_latest === 0) notes.unshift(NEWER_VERSION_NOTE);
  const archivedToday = isArchived ? undefined : archivedOnSamNote(row, now);
  if (archivedToday) notes.unshift(archivedToday);
  const sameSecond = applySameSecondVersionNotes(notes, row, combinedRaw.map(x => x.r).filter(r => sameNumber(r.solicitation_number, row.solicitation_number)));
  const zoneNote = zonelessDeadlineNote(row);
  if (zoneNote) notes.push(zoneNote);
  if (relatedTotal > related.length) notes.push(`${relatedTotal} other notices share this solicitation number; ${related.length} are listed.`);
  if (degradedShards > 0) notes.push("One or more archived history shards were temporarily unavailable; related archived notices or revision history may be incomplete.");

  const contact = (prefix: string) => {
    const c = {title: row[`${prefix}_title`], name: row[`${prefix}_name`], email: row[`${prefix}_email`], phone: row[`${prefix}_phone`], fax: row[`${prefix}_fax`]};
    return Object.values(c).some(v => v) ? c : undefined;
  };
  return {
    found: true,
    ...(isArchived ? {archived: true, archived_on: row.archived_on, archive_source_file: row.source_file} : {}),
    data_as_of: asOf,
    ...freshness,
    notice_id: row.notice_id,
    title: row.title,
    solicitation_number: row.solicitation_number,
    notice_type: row.notice_type,
    original_notice_type: row.base_type,
    latest_version: row.is_latest === 1,
    ...(sameSecond.length ? {same_second_versions: sameSecond} : {}),
    posted_at: easternTimestamp(row.posted_at),
    response_deadline: row.response_deadline,
    response_deadline_assumed_zone: assumedDeadlineZone(row),
    archive_date: row.archive_date,
    agency: {
      department: row.department, sub_tier: row.sub_tier, office: row.office, cgac: row.cgac,
      fpds_code: row.fpds_code, aac_code: row.aac_code,
      office_location: {city: row.office_city, state: row.office_state, zip: row.office_zip, country: row.office_country},
    },
    naics_code: row.naics_code,
    ...naicsFields(row.naics_code),
    psc_code: row.psc_code,
    set_aside: row.set_aside_code ? {code: row.set_aside_code, name: row.set_aside} : null,
    place_of_performance: place(row) ?? null,
    award: award(row) ?? null,
    contacts: [contact("primary_contact"), contact("secondary_contact")].filter(Boolean),
    description: row.description,
    links: {sam_gov: publicLink(row.notice_id), additional_info: row.additional_info_link},
    related_notices: related,
    ...(revisionHistory.length ? {revision_history: revisionHistory} : {}),
    ...(att.hasBucket ? {attachments: att.attachments} : {}),
    ...(att.attachmentText ? {attachment_text: att.attachmentText} : {}),
    notes,
    source: isArchived || archivedSibTotal > 0 || revisionHistory.length > 0 ? ARCHIVED_SOURCE : SOURCE,
  };
}

// ---------- search_attachments ----------

/** Words that are in every text and say little by themselves; in quotes they are looked for. */
const SAYS_LITTLE = /^(?:an?|the|of|for|to|in|on|at|by|with|from|and|or|as|is|are|be|this|that|what|when|where|how|does|do)$/i;
const TEXT_ONLY = "Only the text of attachments is searched here, and many notices have none. For titles and descriptions, use search_opportunities.";
/** Statuses of files some of whose pages gave no text. */
const PARTLY_READ = new Set([PARTLY_UNREADABLE_STATUS, "ok_ocr_partial", "parse_timeout_partial"]);
const quotedList = (words: string[], by = ", ") => words.map(word => JSON.stringify(word)).join(by);
/** "a", "a and b", "a, b and c". */
const inWords = (items: string[]): string => [...(items.length > 2 ? [items.slice(0, -2).join(", ")] : []), items.slice(-2).join(" and ")].join(", ");
const someOf = (items: string[], most = 10): string => (items.length > most ? `${items.slice(0, most).join(", ")} and ${items.length - most} more` : inWords(items));

/** Whether get_opportunity says of a notice that it may be the current version, though another posted in the same second has the label. */
const mayBeCurrent = (notice: Row): boolean => Boolean(notice.same_second || (notice.same_second_versions && !notice.notes?.includes(NEWER_VERSION_NOTE)));

/** The notice get_opportunity would open. The archive is asked only when the active notices do not settle it. */
async function noticeFor(db: Database, args: Args, now: Date, historyDb?: Database, historyDbOlder?: Database): Promise<Row> {
  const which = args.notice_id ? {notice_id: args.notice_id} : {solicitation_number: args.solicitation_number};
  const active: Row = await getOpportunity(db, which, now);
  const typed = str(args, "solicitation_number", 100);
  if (!historyDb || (active.found && (args.notice_id || !typed || !isOther(numberAsked(typed), active)))) return active;
  return await getOpportunity(db, which, now, historyDb, historyDbOlder) as Row;
}

/** Whether OR stands between the words, outside quotes. In one notice each word is looked for separately, which is what it asks for. */
const eitherWord = (args: Args): boolean => /(?<!\S)OR(?!\S)/.test(String(args.keywords).replace(/["\u201c\u201d][^"\u201c\u201d]*["\u201c\u201d]/g, " "));
const EVERY_WORD = "OR was ignored: every word in keywords is required. To find notices with any one of the words, search for each in a call of its own.";

/** search_attachments across notices: one result for each notice that passes the filters and has every word in one attachment. */
async function searchAcross(db: Database, args: Args, terms: Terms, keywordNotes: string[], now: Date, historyDb?: Database, historyDbOlder?: Database, indexDb?: Database): Promise<Row> {
  if (int(args, "max_passages", DEFAULT_PASSAGES, 1, 100) !== DEFAULT_PASSAGES) throw new ToolError("max_passages requires notice_id or solicitation_number.");
  const limit = int(args, "limit", 10, 1, 50);
  const offset = int(args, "offset", 0, 0, MAX_OFFSET);
  const shards = [historyDb, historyDbOlder].filter((d): d is Database => Boolean(d));
  const archived = bool(args, "include_archived") && shards.length > 0;
  const filters = await withAgencyShortCut(db, {...args, keywords: undefined}, shards);
  const q = buildQuery(filters, now, {includeArchivedMode: archived});
  const found = await acrossNotices(indexDb, {terms, active: q, ...(archived ? {archived: buildQuery(filters, now, {archivedTable: true, includeArchivedMode: true})} : {}), limit, offset});
  // Placeholders, not json_each: the origin server lets only the attachment index be asked with that.
  const about = (on: Database, table: string, columns: string, isArchived: boolean) => {
    const ids = found.state === "ok" ? found.notices.filter(notice => notice.archived === isArchived).map(({notice_id}) => notice_id) : [];
    return ids.length ? on.prepare(`SELECT ${columns} FROM ${table} o WHERE o.notice_id IN (${ids.map(() => "?").join(", ")})`).bind(...ids) : undefined;
  };
  const [{asOf, incomplete, results: [active]}, ...older] = await Promise.all([
    readSnapshot(db, now, [about(db, "opportunities", SUMMARY_COLUMNS, false)]),
    ...shards.map(async on => (await about(on, "archived_opportunities", ARCHIVED_SUMMARY_COLUMNS, true)?.all<Row>())?.results ?? []),
  ]);
  const {notes: freshnessNotes, ...freshness} = opportunityFreshness(asOf, now, incomplete);
  const source = archived ? ARCHIVED_SOURCE : SOURCE;
  if (found.state !== "ok") {
    // A category only, never request text.
    console.log(JSON.stringify({event: "attachment_search_unavailable", service: "sam-gov", error: found.reason}));
    // No count: one of 0 would read as a search that found nothing. `incomplete` keeps the answer out of the answer cache.
    return {total_matches: null, returned: 0, offset, next_offset: null, attachments_updated_at: null, data_as_of: asOf, ...freshness, searched: false, incomplete: true, results: [],
      notes: [...freshnessNotes, found.reason === "attachment_index_timeout" ? ATTACHMENT_SEARCH_TOO_LONG : ATTACHMENT_SEARCH_UNAVAILABLE], source};
  }
  const {total, repeats, apart_left_out: apart} = found;
  checkStateCodes(args, {total_matches: total});
  const rows = new Map([...(active ?? []).map((row): [string, Row] => [row.notice_id, summary(row)]), ...older.flat().map((row): [string, Row] => [row.notice_id, summary(row, true)])]);
  const results = found.notices.flatMap(({notice_id, repeat, apart, same_wording, matching_files, files, other_matching_files}): Row[] => {
    const notice = rows.get(notice_id);
    // Gone from the daily file since the search began.
    if (!notice) return [];
    return [{
      ...notice, ...(repeat ? {repeat: true} : {}), ...(apart ? {words_on_different_pages: true} : {}), ...(same_wording === null ? {} : {same_wording}),
      matching_attachments: matching_files,
      attachments: files.map(({match_offset, snippet, page, ...file}) => ({...file, ...(page === null ? {} : {page}), match_offset, snippet})),
      ...(other_matching_files.length ? {other_matching_attachments: other_matching_files} : {}),
    }];
  });
  const end = offset + found.notices.length;
  const next = found.notices.length && end < total && end <= MAX_OFFSET ? end : null;
  const miss = total ? undefined : await agencyMissNote(db, [str(args, "agency", 200) ?? ""]);
  const switches = [...(archived || bool(args, "include_past_deadlines") ? [] : ["include_past_deadlines"]), ...(archived || !shards.length ? [] : ["include_archived"]), ...(bool(args, "include_earlier_versions") ? [] : ["include_earlier_versions"])];
  const byDefault = switches.length ? ", or what is left out by default," : "", orSet = switches.length ? `, or set ${switches.join(", ").replace(/, (?=\w+$)/, " or ")} to true,` : "";
  const windowStart = new Date(now.getTime() - 90 * 86_400_000).toISOString().slice(0, 10);
  const signed = terms.words.filter(({symbols}) => symbols).map(({word}) => word);
  return {
    total_matches: total, returned: results.length, offset, next_offset: next, order: found.order, apart_left_out: apart, attachments_updated_at: found.index_updated_at, data_as_of: asOf, ...freshness, results,
    notes: [
      ...freshnessNotes,
      ...(next !== null ? [`Showing ${offset + 1} through ${end} of ${total}; call again with offset=${end} for more.`] : []),
      ...(!found.notices.length && total ? [`offset ${offset} is past the last of ${total} matches.`] : []),
      ...(found.order === "newest" ? ["The words are on too many attachment pages to rank, so notices are listed newest first. For the best match first, add a filter or search for a longer phrase."] : []),
      ...(found.checked < found.could_have ? [`Only ${found.checked.toLocaleString("en-US")} of the ${found.could_have.toLocaleString("en-US")} attachment pages that could have ${quotedList(signed.length ? signed : terms.without!.words, " or ")} were read for it, those of the newest notices, so some notices ${signed.length ? "may be missing" : "listed may have it"}. Add a filter or another word to have more of them read.`] : []),
      ...keywordNotes, ...(eitherWord(args) ? [EVERY_WORD] : []), ...q.notes,
      ...(bool(args, "include_archived") && !archived ? ["Archived notice history is not configured on this instance; showing active notices only."] : []),
      ...([date(args, "posted_from"), date(args, "posted_to")].some(day => day && day < windowStart) ? [`Attachments are read for notices in a rolling 90-day window, so notices posted before ${windowStart} are not in these results.`] : []),
      ...(miss ? [miss.note] : []),
      ...(total || apart || miss ? [] : found.elsewhere === "together"
        ? [`The keywords match attachments, but the other filters${byDefault} leave out every notice that has them. Change or remove a filter${orSet} rather than ${switches.length ? "change " : ""}the keywords.`]
        : found.elsewhere ? [`The other filters${byDefault} leave out every notice with an attachment that has every word, and in those attachments the words ${found.elsewhere === "apart" ? "are never" : "may not be"} all on the same page or part of it. Try fewer words${found.elsewhere === "apart" ? "" : `, or change or remove a filter${orSet}`.replace(/,$/, "")}.`]
        : terms.words.length > 1 ? ["Nothing matched: every word in keywords is required, all in one attachment. Try fewer words."] : []),
      ...(repeats ? [`${repeats} ${repeats === 1 ? "notice matches" : "notices match"} only in the same words or files as ones listed before ${repeats === 1 ? "it" : "them"}, such as a standard clause or form; ${repeats === 1 ? "it comes last, marked" : "they come last, each marked"} repeat.`] : []),
      ...(apart ? [`${apart}${total ? " more" : ""} ${apart === 1 ? "notice has" : "notices have"} every word in one attachment but never on the same page or part of it, so ${apart === 1 ? "it is" : "they are"} neither listed nor counted. Try fewer words to see ${apart === 1 ? "it" : "them"}.`] : []),
      ...(results.some(row => row.response_deadline_assumed_zone) ? [ASSUMED_ZONE_SEARCH_NOTE] : []),
      TEXT_ONLY,
    ],
    source,
  };
}

/** What the answer says of a notice, from its row, as get_opportunity gives it. */
const noticeOfRow = (row: Row): Row => ({
  notice_id: row.notice_id, title: row.title, solicitation_number: row.solicitation_number, notice_type: row.notice_type,
  agency: {department: row.department, sub_tier: row.sub_tier, office: row.office}, posted_at: easternTimestamp(row.posted_at),
  response_deadline: row.response_deadline, response_deadline_assumed_zone: assumedDeadlineZone(row),
  ...(row.archived ? {archived: true, archived_on: row.archived_on} : {}), latest_version: row.is_latest === 1, ...(row.same_second ? {same_second: true} : {}),
});

/** One notice's attachments after a search: its result, if anything was found, and what the notes say of its files. */
interface Look {
  result?: Row;
  found: Inside;
  link: string;
  /** Its attachments, how many of them have no text, and the names of those and of the ones with some pages that have none. */
  total: number;
  missing: number;
  names: string[];
  partly: string[];
  /** The names of files too long to be read whole. */
  cut: string[];
}
function lookOf(notice: Row, found: Inside, bundle: RawAttachmentBundle | null): Look {
  const link = publicLink(notice.notice_id);
  const manifest = bundle ? buildAttachmentManifest(bundle, notice.notice_id) : null;
  // The index can be a little behind the files it was made from.
  const listed = (index: number, filename: string) => (manifest?.files[index]?.filename === filename ? manifest.files[index] : undefined);
  const skipped = (manifest?.skipped ?? []).filter((file): file is Row => Boolean(file) && typeof file === "object");
  const later = skipped.reduce((sum, {status, remaining_links}) => sum + (status === "notice_time_capped" ? Number(remaining_links) || 0 : 0), 0);
  const unread = skipped.filter(({status}) => status !== "notice_time_capped")
    .map(({filename, url_idx, status}) => ({filename: typeof filename === "string" && filename ? filename : typeof url_idx === "number" ? `attachment link ${url_idx + 1}` : "unnamed file", status: status ?? null}));
  const withoutText = found.without_text.map(file => ({...file, status: listed(file.attachment_index, file.filename)?.status ?? file.status}));
  const files = found.files.map(({attachment_index, filename, status, chars, passages_left_out, passages, ...file}) => {
    const now = listed(attachment_index, filename);
    const [starts, matches] = [passages.map(({match_offset}) => match_offset), passages.map(({found_at}) => found_at)]
      .map(places => (now && bundle ? shownPlaces(bundle, attachment_index, chars, places) : places));
    const context = now && bundle ? attachmentPassageContext(bundle, attachment_index, matches) : null;
    return {
      attachment_index, filename, status: now?.status ?? status, chars: now?.chars ?? chars, ...(context?.notes.length ? {notes: context.notes} : {}),
      ...file, ...(passages_left_out ? {passages_left_out} : {}),
      passages: passages.map(({page, found_at: _, ...passage}, i) => ({...(page === null ? {} : {page}), ...context?.places[i], ...passage, match_offset: starts[i]})),
    };
  });
  return {
    found, link, total: (manifest?.files.length ?? found.files_searched + withoutText.length) + unread.length + later, missing: withoutText.length + unread.length + later,
    names: [...withoutText.map(({filename}) => filename), ...unread.map(({filename}) => filename), ...(later ? [`${later} not read yet`] : [])],
    partly: (manifest?.files ?? []).filter(({status, chars}) => chars > 0 && PARTLY_READ.has(status)).map(({filename}) => filename),
    cut: (manifest?.files ?? []).filter(({notes}) => wasCut(notes)).map(({filename}) => filename),
    ...(files.length ? {result: {
      notice_id: notice.notice_id, title: notice.title, solicitation_number: notice.solicitation_number, notice_type: notice.notice_type,
      department: notice.agency.department, sub_tier: notice.agency.sub_tier, office: notice.agency.office,
      posted_date: notice.posted_at?.slice(0, 10) ?? null, response_deadline: notice.response_deadline, response_deadline_assumed_zone: notice.response_deadline_assumed_zone,
      ...(notice.archived ? {archived: true, archived_on: notice.archived_on} : {}), superseded_by_newer_version: notice.latest_version || mayBeCurrent(notice) ? undefined : true, link,
      matching_attachments: files.length, words_not_found: found.words_not_found, attachments_searched: found.files_searched,
      attachments_without_text: [...withoutText, ...unread], attachments: files,
    }} : {}),
  };
}

/** The notes on a search inside one notice, or inside several that share a solicitation number. `newest`: the notice to name when none has
 * attachments; null when that is not to be said. */
function insideNotes(looks: Look[], terms: Terms, keywordNotes: string[], newest?: string | null): string[] {
  const several = looks.length > 1;
  const sum = (of: (look: Look) => number) => looks.reduce((all, look) => all + of(look), 0);
  const [shown, passages, leftOut] = [sum(({found}) => found.passages_shown), sum(({found}) => found.passages_total), sum(({found}) => found.passages_left_out)];
  const [total, missing, partly] = [sum(({total}) => total), sum(({missing}) => missing), sum(({partly}) => partly.length)];
  const nowhere = terms.words.map(({word}) => word).filter(word => looks.every(({found}) => found.words_not_found.includes(word)));
  const files = looks.flatMap(({found}) => found.files);
  // A file with passages says of itself that it was cut.
  const cut = nowhere.length ? sum(({cut}) => cut.length) : 0;
  const same = looks.flatMap(({found}) => found.same_text);
  const hidden = terms.words.map(({word}) => word).filter(word => !nowhere.includes(word) && !files.some(({passages}) => passages.some(passage => passage.words.includes(word))) && !files.some(({passages, passages_found}) => passages.length < passages_found));
  const matched = passages + leftOut;
  const [their, mode] = several ? ["these notices'", "With a solicitation number"] : ["this notice's", "With one notice"];
  const [is, it] = missing === 1 ? ["has", "it was"] : ["have", "they were"];
  const namesOf = (of: (look: Look) => string[]) => someOf([...new Set(looks.flatMap(of))]);
  const open = (count: number, of: (look: Look) => number) => {
    const links = looks.filter(of).map(({link}) => link);
    return `Open ${count === 1 ? "it" : "them"} on ${several ? "SAM.gov" : "its SAM.gov page"}: ${someOf(links)}`;
  };
  return [
    ...(shown < passages ? [`Showing ${shown} of ${passages} passages. Raise max_passages, or search for fewer words or a longer phrase, to see the rest.`] : []),
    ...(nowhere.length && looks.some(({found}) => found.files_searched) ? [`Not found in any of ${their} attachments that have text: ${quotedList(nowhere)}.`] : []),
    ...(hidden.length ? [`Found only in passages that were left out: ${quotedList(hidden)}.`] : []),
    ...(!total ? newest === null ? [] : [`No attachments were found for this notice. It may have none, be newly posted, or have them on another site or behind a sign-in: see its SAM.gov page: ${newest ? publicLink(newest) : looks[0].link}`]
      : missing ? [`${missing} of ${their} ${total} attachment${total === 1 ? "" : "s"} ${is} no text here, so ${it} not searched: ${namesOf(({names}) => names)}. ${open(missing, ({missing}) => missing)}`] : []),
    ...(partly ? [`Some pages of ${partly} of ${their} ${total} attachment${total === 1 ? "" : "s"} have no text here, so they were not searched: ${namesOf(({partly}) => partly)}. ${open(partly, ({partly}) => partly.length)}`] : []),
    ...(cut ? [`${cut} of ${their} ${total} attachment${total === 1 ? "" : "s"} ${cut === 1 ? "was" : "were"} too long to be read whole, so part of ${cut === 1 ? "it" : "each"} was not searched: ${namesOf(({cut}) => cut)}. ${open(cut, ({cut}) => cut.length)}`] : []),
    ...(same.length ? [`${same.length} of ${their} ${total} attachments ${same.length === 1 ? "has" : "have"} the same text as another one, so that text was searched once${several ? "" : `: attachment_index ${someOf(same.map(({attachment_index, as}) => `${attachment_index} (same as ${as})`), 5)}`}.`] : []),
    ...keywordNotes,
    ...(terms.without && matched ? [leftOut
      ? `Passages that mention ${quotedList(terms.without.words, " or ")} were left out: ${leftOut} of the ${matched} found. ${mode}, a minus leaves out passages, not whole attachments, and matches_by_word still counts the words in them.`
      : `No passage found mentions ${quotedList(terms.without.words, " or ")}, so none was left out. ${mode}, a minus leaves out passages, not whole attachments.`] : []),
  ];
}

/** search_attachments: every passage of one notice's attachments, or of those of the notices that share a solicitation number, that has any
 * of the words, by word, and which words are nowhere in it. */
export async function searchAttachments(db: Database, args: Args, now = new Date(), historyDb?: Database, historyDbOlder?: Database, attachmentsR2?: AttachmentsBucket, indexDb?: Database): Promise<Row> {
  unknownKeys(args, ATTACHMENT_SEARCH_ARGS);
  const keywords = str(args, "keywords", 300);
  if (keywords === undefined) throw new ToolError("keywords is required.");
  const most = int(args, "max_passages", DEFAULT_PASSAGES, 1, 100);
  const one = ["notice_id", "solicitation_number"].find(key => str(args, key) !== undefined);
  // Plurals help inside one notice. Across notices they rank worse, and acrossNotices does not take them.
  const terms = attachmentTerms(keywords, {plurals: one !== undefined});
  const keywordNotes = [
    ...[...keywords.matchAll(/(?<!\S)([-\u2212\u2013\u2014]+([.+#$&@]*\p{N}[^\s"]*))/gu)].map(([, typed, word]) => `${JSON.stringify(typed)} was read as ${JSON.stringify(word)}, a number to look for; write NOT ${word} to leave it out.`),
    ...[...keywords.matchAll(/(?<![\p{L}\p{N}\p{M}])([\p{L}\p{N}\p{M}]{1,2})\*/gu)].map(([, word]) => `* was ignored after ${JSON.stringify(word)}: it needs at least three letters or digits before it.`),
    ...terms.ignored.map(({symbols, typed}) => `${[...symbols].join(" ")} was ignored in ${JSON.stringify(typed)}: the only symbols matched are +, #, %, $, & and @, and a dot in front of a word.`),
  ];
  const small = terms.words.filter(({word, quoted}) => !quoted && SAYS_LITTLE.test(word));
  if (small.length && small.length < terms.words.length) {
    terms.words = terms.words.filter(term => !small.includes(term));
    keywordNotes.push(`Not required in keywords: ${quotedList([...new Set(small.map(({word}) => word.toLowerCase()))])}. Such words say little about what a notice is for; put a word in double quotes to require it.`);
  }
  const words = terms.words.length, limitOf = one ? MAX_INSIDE_WORDS : MAX_ACROSS_WORDS;
  if (words > limitOf) throw new ToolError(`keywords has ${words} words and phrases. Use at most ${limitOf} in a call.`);
  if (!one) return searchAcross(db, args, terms, keywordNotes, now, historyDb, historyDbOlder, indexDb);
  // Any limit does no harm, and clients send the default.
  if (int(args, "offset", 0, 0, MAX_OFFSET) > 0) {
    throw new ToolError(`offset must be 0 with ${one}: ${one === "notice_id" ? "there is only one notice to list" : "its notices are all listed at once"}. For more passages from each attachment, raise max_passages. To read on in one, call get_opportunity with its attachment_index and attachment_offset.`);
  }
  // The switches do no harm: a notice is found whatever its deadline or archive date, and include_earlier_versions adds the earlier
  // versions under a solicitation number.
  const filters = Object.keys(ATTACHMENT_FILTERS).filter(key => !key.startsWith("include_") && ![undefined, null, ""].includes(args[key] as any) && !(Array.isArray(args[key]) && !(args[key] as unknown[]).length));
  if (filters.length) throw new ToolError(`Leave out ${inWords(filters)} with ${one}: only ${one === "notice_id" ? "that notice's attachments" : "the attachments of notices with that number"} are searched.`);

  const how = {terms, perFile: most, most: Math.max(PASSAGES_SHOWN, 3 * most)};
  const number = str(args, "solicitation_number", 100);
  // Several notices can have the number: a sources sought, its solicitation, the award, the justification. Each amendment is a version
  // of its notice, left out as across notices.
  const shared = one === "notice_id" ? undefined : await insideShared(indexDb, {forms: numbersToSearch(number!), columns: SUMMARY_COLUMNS, earlier: bool(args, "include_earlier_versions"),
    ...(historyDb ? {archivedSince: new Date(now.getTime() - 100 * 86_400_000).toISOString().slice(0, 10)} : {}), ...how});
  let notice = await noticeFor(db, args, now, historyDb, historyDbOlder);
  // The number may be posted only with an ending.
  const [posted] = notice.found || shared?.state !== "ok" ? [] : shared.notices;
  if (posted) notice = {...noticeOfRow(posted.row), found: true, data_as_of: notice.data_as_of};
  if (!notice.found) {
    const asked = args.notice_id ? `ID ${String(args.notice_id).trim().toLowerCase()}` : `solicitation number ${JSON.stringify(str(args, "solicitation_number", 100))}`;
    throw new ToolError(`No notice with ${asked} is in SAM.gov's public daily file${notice.data_as_of ? ` of ${notice.data_as_of}` : ""}${historyDb ? " or the 6-year archive" : ""}. Check it against search_opportunities results.`);
  }
  const asOf = notice.data_as_of;
  const {notes: freshnessNotes, ...freshness} = opportunityFreshness(asOf, now);
  const answer = (results: Row[], notes: string[], updated: string | null) => ({
    total_matches: results.length, returned: results.length, offset: 0, next_offset: null, attachments_updated_at: updated, data_as_of: asOf, ...freshness,
    results, notes: [...freshnessNotes, ...notes, TEXT_ONLY], source: notice.archived || results.some(({archived}) => archived) ? ARCHIVED_SOURCE : SOURCE,
  });
  // No count: one of 0 would read as a search that found nothing. `incomplete` keeps the answer out of the answer cache.
  const notSearched = (why: string) => ({...answer([], [], null), total_matches: null, searched: false, incomplete: true, notes: [...freshnessNotes, why], notice_id: notice.notice_id, link: publicLink(notice.notice_id)});
  const unavailable = (reason: string) => {
    // A category only, never request text.
    console.log(JSON.stringify({event: "attachment_search_unavailable", service: "sam-gov", error: reason}));
    return notSearched(ATTACHMENT_SEARCH_UNAVAILABLE);
  };
  const bundleOf = (id: string) => fetchAttachmentBundle(attachmentsR2, id, {throwOnError: true}).catch(() => undefined);

  if (shared && shared.state !== "ok") return unavailable(shared.reason);
  const withText = shared?.notices.filter(({inside}) => inside.files_searched) ?? [];
  const endings = shared && numbersToSearch(number!).length > solicitationNumberForms(number!).length && (shared.sharing > shared.notices.length || shared.notices.some(({row}) => NUMBER_ENDINGS.some(ending => row.solicitation_number?.endsWith(ending))));
  const shares = shared && shared.sharing > 1 && withText.length
    ? [`${shared.sharing} notices share this solicitation number${endings ? ", counting those with an ending such as _1" : ""}; the ${withText.length} with searchable attachment text ${withText.length === 1 ? "was" : "were all"} searched.`] : [];
  // What was searched is not all there is when an earlier version has text of its own.
  const earlier = shared?.earlier_with_text ?? 0;
  const [theirs, many] = [shared && shared.sharing > 1, earlier > 1];
  const earlierNote = !earlier ? [] : [`${many ? `Earlier versions of ${theirs ? "these notices" : "this notice"} have` : `An earlier version of ${theirs ? "one of these notices" : "this notice"} has`} attachment text. Set include_earlier_versions to true to search ${many ? "them" : "it"}.`];
  if (shared && withText.length > 1) {
    const looks: Look[] = [];
    // One at a time: the files of one notice can be tens of megabytes.
    for (const {row, inside} of withText) {
      const files = await bundleOf(row.notice_id);
      if (files === undefined) return unavailable("attachment_bundle");
      looks.push(lookOf(noticeOfRow(row), inside, files));
    }
    return answer(looks.flatMap(({result}) => result ?? []), [
      ...shares, ...earlierNote,
      ...insideNotes(looks, terms, keywordNotes),
    ], shared.index_updated_at);
  }
  const only = withText[0] ?? shared?.notices.find(({inside}) => inside.without_text.length) ?? shared?.notices[0];
  if (only) notice = noticeOfRow(only.row);
  const [inside, bundle] = await Promise.all([only ? {state: "ok" as const, ...only.inside} : insideNotice(indexDb, {noticeId: notice.notice_id, others: notice.same_second_versions, ...how}), bundleOf(notice.notice_id)]);
  if (inside.state !== "ok") return unavailable(inside.reason);
  const found: Inside = inside;
  const twins = "others_with_text" in inside ? inside.others_with_text ?? [] : [];
  if (bundle === undefined) return unavailable("attachment_bundle");
  if (!found.indexed) {
    if (bundle?.files?.length) return notSearched(`This notice's attachments are being updated, so they cannot be searched for the moment. Try again later, or read them with get_opportunity.`);
    const posted = typeof notice.posted_at === "string" ? notice.posted_at.slice(0, 10) : null;
    if (!earlier && (notice.archived || (posted && !isWithin90Days(notice.posted_at, now)))) {
      throw new ToolError(`The text of attachments covers active notices in a rolling 90-day window, and this one ${notice.archived ? "is archived" : `was posted on ${posted}`}. Open its attachments on its SAM.gov page: ${publicLink(notice.notice_id)}`);
    }
  }
  const look = lookOf(notice, found, bundle);
  return answer(look.result ? [look.result] : [], [
    ...shares, ...earlierNote,
    ...(twins.length ? [`Another version of this notice (${twins.join(", ")}) was posted in the same second (${notice.posted_at}) and has searchable attachment text; SAM.gov's file does not say which one is newer, so search it too, by its notice_id.`] : []),
    ...insideNotes([look], terms, keywordNotes, earlier ? null : shared?.newest ?? notice.notice_id),
    // Of one that may be the current version, what get_opportunity says of it.
    ...(notice.latest_version ? [] : mayBeCurrent(notice) ? twins.length ? [] : (notice.notes ?? []).filter((note: string) => note.startsWith("Another version of this notice (")) : [`A newer version of this notice exists; in get_opportunity's answer for this one, related_notices entries with latest_version true are current.`]),
  ], found.index_updated_at);
}

async function summarizeOpportunitiesOnce(db: Database, args: Args, now = new Date(), historyDb?: Database, historyDbOlder?: Database) {
  unknownKeys(args, SUMMARY_ARGS);
  const includeArchived = bool(args, "include_archived");
  const groupBy = str(args, "group_by", 40);
  if (!groupBy || !Object.hasOwn(GROUPS, groupBy)) throw new ToolError(`group_by must be one of: ${Object.keys(GROUPS).join(", ")}.`);
  const top = int(args, "top", 25, 1, 100);
  const column = GROUPS[groupBy].startsWith("substr") ? "substr(o.posted_date, 1, 7)" : `o.${GROUPS[groupBy]}`;
  const byMonth = groupBy === "posted_month";

  const noRespSelect = noResponseSelect(args, groupBy === "notice_type");
  if (!includeArchived || !historyDb) {
    const q = buildQuery(args, now);
    const where = whereSql(q);
    const office = officeStateQuery(db, args, now);
    const actFacetFrom = facetFrom(q, args, false);
    const counted = countWithArchiveDay(q, now);
    const {asOf, incomplete, results: [groupRows, countRows, officeRows]} = await readSnapshot(db, now, [
      db.prepare(`SELECT ${column} AS value, COUNT(*) AS count FROM ${actFacetFrom}${where} GROUP BY value ORDER BY ${byMonth ? "value DESC" : "count DESC, value"} LIMIT ?`).bind(...q.params, top),
      db.prepare(`SELECT ${counted.n}, COUNT(DISTINCT CASE WHEN ${counted.hidden} THEN NULL ELSE ${column} END) + MAX(CASE WHEN ${counted.hidden} THEN 0 ELSE ${column} IS NULL END) AS g${noResponseSelect(args, groupBy === "notice_type", counted.hidden)} FROM ${actFacetFrom}${counted.where}`).bind(...counted.params),
      office?.statement,
    ]);
    const groups = (groupRows ?? []) as {value: string | null; count: number}[];
    const count = countRows?.[0];
    const hint = officeStateHint(office?.state, officeRows);
    const total = count?.n ?? 0;
    const shown = groups.reduce((sum, g) => sum + g.count, 0);
    const typeNote = noResponseNote(Number(count?.nr ?? 0), total);
    const rows = byMonth ? [...groups].reverse() : groups;
    const {notes: freshnessNotes, ...freshness} = opportunityFreshness(asOf, now, incomplete);
    const archWindow = `${historyWindowYears(historyDb, historyDbOlder)}-year`;
    const monthNote = byMonth ? `Months are in order. Each month counts only notices still active today; SAM.gov archives notices over time, so earlier months look smaller and the counts are not a posting trend.${historyDb ? ` Set include_archived to true for full monthly counts across the ${archWindow} history window.` : ""}` : undefined;
    const archUnavailable = includeArchived && !historyDb ? "Archived notice history is not configured on this instance; counting active notices only." : undefined;
    return {
      group_by: groupBy,
      total_matches: total,
      distinct_values: count?.g ?? 0,
      groups: rows.map(g => formatGroupRow(groupBy, g.value, g.count)),
      other_count: total - shown,
      data_as_of: asOf,
      ...freshness,
      notes: [...q.notes, ...[archiveDayNote(Number(count?.archive_day ?? 0))].filter((n): n is string => !!n), ...freshnessNotes, ...[archUnavailable, typeNote, monthNote, hint, total === 0 ? (await agencyMissNote(db, [str(args, "agency", 200) ?? ""]))?.note : undefined].filter((n): n is string => !!n)],
      source: SOURCE,
    };
  }

  // Cross-DB summary across active DB + rolling 6-year archive
  const q = buildQuery(args, now, {includeArchivedMode: true});
  const hq = buildQuery(args, now, {archivedTable: true, includeArchivedMode: true});
  const activeWhere = whereSql(q);
  const histWhere = whereSql(hq);
  const activeOffice = officeStateQuery(db, args, now, {includeArchivedMode: true});
  const ROLLUP_KEY_FOR_GROUP: Record<string, "agency" | "notice_type" | "set_aside" | "naics" | "timeline"> = {
    agency: "agency",
    notice_type: "notice_type",
    set_aside: "set_aside",
    naics: "naics",
    posted_month: "timeline",
  };
  const SUMMARY_ROLLUP_DIMS = new Set(["sub_tier", "office", "naics", "psc", "place_of_performance_state", "office_state"]);
  const rollupGroupKey = ROLLUP_KEY_FOR_GROUP[groupBy];
  const postedFrom = date(args, "posted_from");
  const postedTo = date(args, "posted_to");
  const isMonthEnd = (d: string): boolean => {
    const [y, m, dd] = d.split("-").map(Number);
    if (!y || !m || !dd) return false;
    return dd === new Date(Date.UTC(y, m, 0)).getUTCDate();
  };
  const sumNoticeTypes = list(args, "notice_types", /./, "a SAM.gov notice type", NOTICE_TYPES);
  const sumSetAsides = list(args, "set_aside_codes", /./, "a SAM.gov set-aside code", SET_ASIDE_CODES);
  const sumAgency = str(args, "agency", 200);
  const dateOkForRollup = (!postedFrom && !postedTo) || (
    groupBy === "posted_month" &&
    (!postedFrom || postedFrom.endsWith("-01")) &&
    (!postedTo || isMonthEnd(postedTo))
  );
  const noOtherFilters =
    !hq.fts &&
    parsedList(args, "naics_codes").length === 0 &&
    parsedList(args, "psc_codes").length === 0 &&
    str(args, "place_of_performance_state", 2) === undefined &&
    str(args, "office_state", 2) === undefined &&
    str(args, "solicitation_number", 100) === undefined &&
    !date(args, "deadline_from") &&
    !date(args, "deadline_to") &&
    !bool(args, "include_earlier_versions");

  type SummaryRollupSpec = {statusKey: string; codes: string[] | null; partialMap?: boolean; summaryDims?: boolean};
  const rollupSpec: SummaryRollupSpec | null = (() => {
    if (!noOtherFilters) return null;
    // Unfiltered 6 extra dimensions (sub_tier, office, naics, psc, place_of_performance_state, office_state)
    if (!postedFrom && !postedTo && sumAgency === undefined && !sumNoticeTypes.length && !sumSetAsides.length && SUMMARY_ROLLUP_DIMS.has(groupBy)) {
      return {statusKey: "explorer_summary_rollups", codes: null, summaryDims: true};
    }
    if (!rollupGroupKey || !dateOkForRollup) return null;
    if (sumAgency !== undefined) {
      if (sumNoticeTypes.length || sumSetAsides.length) return null;
      const canon = canonicalDepartment(sumAgency);
      if (!canon) return null;
      return {statusKey: "explorer_agency_rollups", codes: [canon], partialMap: true};
    }
    if (!sumNoticeTypes.length && !sumSetAsides.length) {
      return {statusKey: "explorer_overview_rollup", codes: null};
    }
    if (sumNoticeTypes.length > 0 && !sumSetAsides.length) {
      return {statusKey: "explorer_nt_rollups", codes: sumNoticeTypes};
    }
    if (sumSetAsides.length > 0 && !sumNoticeTypes.length) {
      return {statusKey: "explorer_sa_rollups", codes: sumSetAsides};
    }
    return null;
  })();

  type RollupBucket = {value: string | null; count: number};
  type RollupObj = {total?: number; notice_type?: RollupBucket[]; naics_distinct?: number; naics_null_count?: number; [k: string]: unknown};
  type SummaryDimEntry = {distinct?: number; null_count?: number; top?: RollupBucket[]};
  type SummaryDimsRollup = {total?: number; nr_total?: number; dimensions?: Record<string, SummaryDimEntry>};
  type ExtractedRollup = {rows: Row[]; overrideTotal?: number; overrideDistinct?: number};

  const extractSummaryRollup = (rawRollup: unknown): ExtractedRollup | null => {
    if (typeof rawRollup !== "string" || !rollupSpec) return null;
    let parsed: unknown;
    try { parsed = JSON.parse(rawRollup); } catch { return null; }
    if (!parsed || typeof parsed !== "object") return null;

    if (rollupSpec.summaryDims) {
      const sr = parsed as SummaryDimsRollup;
      const dim = sr.dimensions?.[groupBy];
      if (typeof sr.total !== "number" || !dim || !Array.isArray(dim.top) || typeof dim.distinct !== "number") {
        return null;
      }
      const rowsList: RollupBucket[] = dim.top.map(r => ({value: r.value ?? null, count: Number(r.count ?? 0)}));
      if (typeof dim.null_count === "number" && dim.null_count > 0 && !rowsList.some(r => r.value === null)) {
        rowsList.push({value: null, count: dim.null_count});
      }
      if (rowsList.length < top && rowsList.length < dim.distinct) return null;
      const nrTotal = typeof sr.nr_total === "number" ? sr.nr_total : 0;
      const mapped = rowsList.map((r, i) => ({
        value: r.value,
        count: r.count,
        ...(i === 0 && nrTotal > 0 ? {nr: nrTotal} : {}),
      }));
      return {rows: mapped, overrideTotal: sr.total, overrideDistinct: dim.distinct};
    }

    if (!rollupGroupKey) return null;
    let combined: RollupObj;
    let combinedNaicsDistinct: number | undefined;
    let combinedNaicsNullCount: number | undefined;
    if (rollupSpec.codes === null) {
      combined = parsed as RollupObj;
      if (typeof combined.naics_distinct === "number") combinedNaicsDistinct = combined.naics_distinct;
      if (typeof combined.naics_null_count === "number") combinedNaicsNullCount = combined.naics_null_count;
    } else {
      const map = parsed as Record<string, RollupObj>;
      if (rollupSpec.partialMap && rollupSpec.codes.some(c => !Object.hasOwn(map, c) || !map[c])) {
        return null;
      }
      const slices = rollupSpec.codes.map(c => map[c]).filter((x): x is RollupObj => Boolean(x && typeof x === "object"));
      const sumBucket = (key: string): RollupBucket[] => {
        const m = new Map<string | null, number>();
        for (const s of slices) {
          const arr = s[key];
          if (!Array.isArray(arr)) continue;
          for (const r of arr as RollupBucket[]) {
            const k = r.value ?? null;
            m.set(k, (m.get(k) ?? 0) + Number(r.count ?? 0));
          }
        }
        return [...m.entries()].map(([value, count]) => ({value, count}));
      };
      combined = {
        total: slices.reduce((sum, s) => sum + Number(s.total ?? 0), 0),
        notice_type: sumBucket("notice_type"),
        [rollupGroupKey]: sumBucket(rollupGroupKey),
      };
      if (slices.length === 1 && typeof slices[0].naics_distinct === "number") {
        combinedNaicsDistinct = slices[0].naics_distinct;
        if (typeof slices[0].naics_null_count === "number") combinedNaicsNullCount = slices[0].naics_null_count;
      }
    }
    const rows = combined[rollupGroupKey] as RollupBucket[] | undefined;
    const expectedTotal = typeof combined.total === "number" ? combined.total : null;
    const rowSum = Array.isArray(rows) ? rows.reduce((s, r) => s + Number(r.count ?? 0), 0) : -1;
    if (!Array.isArray(rows) || expectedTotal === null) return null;
    const truncatedNaicsOk =
      groupBy === "naics" &&
      combinedNaicsDistinct !== undefined &&
      rows.length >= top;
    if (rowSum !== expectedTotal && !truncatedNaicsOk) return null;
    const fromYm = postedFrom ? postedFrom.slice(0, 7) : undefined;
    const toYm = postedTo ? postedTo.slice(0, 7) : undefined;
    const baseFiltered = (fromYm || toYm)
      ? rows.filter(r => {
          const ym = typeof r.value === "string" ? r.value : "";
          if (!ym) return false;
          if (fromYm && ym < fromYm) return false;
          if (toYm && ym > toYm) return false;
          return true;
        })
      : rows;
    const filteredRows = (truncatedNaicsOk && typeof combinedNaicsNullCount === "number" && combinedNaicsNullCount > 0 && !baseFiltered.some(r => r.value === null))
      ? [...baseFiltered, {value: null, count: combinedNaicsNullCount}]
      : baseFiltered;
    // Coverage compares the date-filtered rollup rows only: the appended blank-NAICS bucket
    // is extra coverage, not a filtered-out month, so it must not zero the archived nr count.
    const isFullCoverage = baseFiltered.length === rows.length;
    const nrTotal = (sumNoticeTypes.length > 0 || groupBy === "notice_type" || !isFullCoverage)
      ? 0
      : (combined.notice_type ?? []).reduce(
          (s, r) => s + (NO_RESPONSE_TYPES.includes(String(r.value ?? "")) ? Number(r.count ?? 0) : 0),
          0,
        );
    const mapped = filteredRows.map((r, i) => ({
      value: r.value,
      count: Number(r.count ?? 0),
      ...(i === 0 && nrTotal > 0 ? {nr: nrTotal} : {}),
    }));
    if (truncatedNaicsOk) {
      return {rows: mapped, overrideTotal: expectedTotal, overrideDistinct: combinedNaicsDistinct};
    }
    return {rows: mapped};
  };

  type HistSnapResult = {
    asOf: string | null;
    cutoff?: string | null;
    results: (Row[] | undefined)[];
    overrideTotal?: number;
    overrideDistinct?: number;
  };
  const histDbs = [historyDb, historyDbOlder].filter((d): d is Database => Boolean(d));
  const actFacetFrom = facetFrom(q, args, false, groupBy);
  const histFacetFrom = facetFrom(hq, args, true, groupBy);
  const tryActiveMirror = Boolean(rollupSpec && !activeOffice);

  const runHistSnaps = (): Promise<HistSnapResult[]> => Promise.all(
    histDbs.map(async hdb => {
      if (histDbs.length > 1 && !await archiveShardInDateRange(hdb, args)) {
        const metaOnly = await readSnapshot(hdb, now, [], HISTORY_LOAD_SQL);
        return {asOf: metaOnly.asOf, cutoff: metaOnly.cutoff, results: [[], [{n: 0}]] as (Row[] | undefined)[]};
      }
      const hOff = officeStateQuery(hdb, args, now, {archivedTable: true, includeArchivedMode: true});
      if (rollupSpec && !hOff) {
        const snap = await readSnapshot(hdb, now, [
          hdb.prepare("SELECT value FROM history_status WHERE key = ? LIMIT 1").bind(rollupSpec.statusKey),
        ], HISTORY_LOAD_SQL);
        const extracted = extractSummaryRollup(snap.results[0]?.[0]?.value);
        if (extracted !== null) {
          return {
            asOf: snap.asOf,
            cutoff: snap.cutoff,
            results: [extracted.rows, undefined] as (Row[] | undefined)[],
            overrideTotal: extracted.overrideTotal,
            overrideDistinct: extracted.overrideDistinct,
          };
        }
      }
      return readSnapshot(hdb, now, [
        hdb.prepare(`SELECT ${column} AS value, COUNT(*) AS count${noRespSelect} FROM ${histFacetFrom}${histWhere} GROUP BY value`).bind(...hq.params),
        hOff?.statement,
      ], HISTORY_LOAD_SQL);
    }),
  );

  let actSnap: {asOf: string | null; cutoff?: string | null; incomplete?: unknown; results: (Row[] | undefined)[]};
  let histSnaps: HistSnapResult[];
  if (tryActiveMirror && rollupSpec) {
    // Fast path: check active D1 mirrored archive rollups in the same batch as the active
    // summary (~15ms), avoiding Origin round-trips altogether when the mirror hits.
    actSnap = await readSnapshot(db, now, [
      db.prepare(`SELECT ${column} AS value, COUNT(*) AS count${noRespSelect} FROM ${actFacetFrom}${activeWhere} GROUP BY value`).bind(...q.params),
      activeOffice?.statement,
      db.prepare("SELECT value FROM load_status WHERE key = ? LIMIT 1").bind(`archive_${rollupSpec.statusKey}`),
      db.prepare("SELECT value FROM load_status WHERE key = 'archive_history_meta' LIMIT 1").bind(),
    ]);
    const extracted = extractSummaryRollup(actSnap.results[2]?.[0]?.value);
    if (extracted !== null) {
      let mirrorCutoff: string | null = null;
      const rawMeta = actSnap.results[3]?.[0]?.value;
      if (typeof rawMeta === "string") {
        try { mirrorCutoff = (JSON.parse(rawMeta) as Row)?.retention_cutoff_posted_date ?? null; } catch { /* ignore */ }
      }
      histSnaps = [{
        asOf: actSnap.asOf,
        cutoff: mirrorCutoff,
        results: [extracted.rows, undefined],
        overrideTotal: extracted.overrideTotal,
        overrideDistinct: extracted.overrideDistinct,
      }];
    } else {
      histSnaps = await runHistSnaps();
    }
  } else {
    [actSnap, histSnaps] = await Promise.all([
      readSnapshot(db, now, [
        db.prepare(`SELECT ${column} AS value, COUNT(*) AS count${noRespSelect} FROM ${actFacetFrom}${activeWhere} GROUP BY value`).bind(...q.params),
        activeOffice?.statement,
      ]),
      runHistSnaps(),
    ]);
  }
  const earliestCutoff = histSnaps.map(s => s.cutoff).filter((c): c is string => Boolean(c)).sort()[0];

  const counts = new Map<string | null, number>();
  let activeTotal = 0, archivedTotal = 0, noResponse = 0, minDistinct = 0;
  for (const r of (actSnap.results[0] ?? []) as {value: string | null; count: number; nr?: number}[]) {
    const key = r.value ?? null;
    counts.set(key, (counts.get(key) ?? 0) + r.count);
    activeTotal += r.count;
    noResponse += Number(r.nr ?? 0);
  }
  for (const s of histSnaps) {
    let shardSum = 0;
    for (const r of (s.results[0] ?? []) as {value: string | null; count: number; nr?: number}[]) {
      const key = r.value ?? null;
      counts.set(key, (counts.get(key) ?? 0) + r.count);
      shardSum += r.count;
      noResponse += Number(r.nr ?? 0);
    }
    archivedTotal += s.overrideTotal !== undefined ? s.overrideTotal : shardSum;
    if (s.overrideDistinct !== undefined && s.overrideDistinct > minDistinct) {
      minDistinct = s.overrideDistinct;
    }
  }
  const total = activeTotal + archivedTotal;
  const allGroups = [...counts.entries()].map(([value, count]) => ({value: value ?? "(blank)", rawKey: value, count}));
  if (byMonth) {
    allGroups.sort((a, b) => String(b.rawKey ?? "").localeCompare(String(a.rawKey ?? "")));
  } else {
    allGroups.sort((a, b) => (b.count - a.count) || String(a.value).localeCompare(String(b.value)));
  }
  const topSlice = allGroups.slice(0, top);
  const shown = topSlice.reduce((sum, g) => sum + g.count, 0);
  const rows = byMonth ? [...topSlice].reverse() : topSlice;

  const combinedOfficeCount = (actSnap.results[1]?.[0]?.n ?? 0) + histSnaps.reduce((sum, s) => sum + Number(s.results[1]?.[0]?.n ?? 0), 0);
  const hint = officeStateHint(activeOffice?.state, [{n: combinedOfficeCount}]);
  const typeNote = noResponseNote(noResponse, total);
  const {notes: freshnessNotes, ...freshness} = opportunityFreshness(actSnap.asOf, now, actSnap.incomplete);
  const windowLabel = `${historyWindowYears(historyDb, historyDbOlder)}-year`;
  const historyNote = `Includes active notices (${activeTotal}) and archived notices (${archivedTotal}${earliestCutoff ? `, archived window since ${earliestCutoff}` : `, ${windowLabel} rolling archive`}).`;
  const monthNote = byMonth ? `Months are in order and include both active and archived notices within the ${windowLabel} history window.` : undefined;

  return {
    group_by: groupBy,
    total_matches: total,
    active_matches: activeTotal,
    archived_matches: archivedTotal,
    distinct_values: Math.max(counts.size, minDistinct),
    groups: rows.map(({rawKey, count}) => formatGroupRow(groupBy, rawKey, count)),
    other_count: total - shown,
    data_as_of: actSnap.asOf,
    ...freshness,
    notes: [historyNote, ...[preWindowNote(args, earliestCutoff, windowLabel, byMonth ? (rows[0]?.rawKey ?? null) : null)].filter((n): n is string => !!n), ...q.notes, ...freshnessNotes, ...[typeNote, monthNote, hint, total === 0 ? (await agencyMissNote(db, [str(args, "agency", 200) ?? ""]))?.note : undefined].filter((n): n is string => !!n)],
    source: ARCHIVED_SOURCE,
  };
}

export async function getDataStatus(db: Database, _args: Args, now = new Date(), historyDb?: Database, historyDbOlder?: Database) {
  unknownKeys(_args, []);
  const s = await status(db);
  // Fast path: if active DB mirrors the combined 6-year archive metadata (written nightly by load_sam_opportunities.py),
  // reuse s.archive_history_meta already read by status(db) without an extra D1 query or waking cold archive replicas.
  const mirroredHistory: Row | null = (historyDb && s.archive_history_meta && typeof s.archive_history_meta === "object")
    ? (s.archive_history_meta as Row)
    : null;
  const [hsSettled, hsoSettled] = mirroredHistory
    ? [{status: "fulfilled" as const, value: {} as Row}, {status: "fulfilled" as const, value: {} as Row}]
    : await Promise.allSettled([
        historyDb ? status(historyDb, "history_status") : Promise.resolve({} as Row),
        historyDbOlder ? status(historyDbOlder, "history_status") : Promise.resolve({} as Row),
      ]);
  if (hsSettled.status === "rejected") throw hsSettled.reason;
  if (hsoSettled.status === "rejected") throw hsoSettled.reason;
  const hs = hsSettled.value;
  const hso = hsoSettled.value;
  const freshness = opportunityFreshness(s.file_date ?? null, now, s[INCOMPLETE_KEY]);
  const incomplete = loadIncomplete(s[INCOMPLETE_KEY]);
  if (!s.file_date) {
    return {...freshness, status: "not_loaded", api_key_required: false, message: "The opportunities database has not been loaded yet.", source: SOURCE};
  }
  const ageDays = Math.floor((now.getTime() - Date.parse(s.file_date + "T00:00:00Z")) / 86400000);
  const hasHistory = Boolean(mirroredHistory) || typeof hs.archived_notices === "number";
  const hasOlder = !mirroredHistory && typeof hso.archived_notices === "number" && hso.archived_notices > 0;
  const isSixYear = mirroredHistory
    ? mirroredHistory.retention_window === "6 years rolling"
    : (hasOlder || hs.retention_window === "6 years rolling" || (historyDb?.retentionYears ?? 0) >= 6);
  const totalArchived = mirroredHistory
    ? Number(mirroredHistory.archived_notices ?? 0)
    : (hasHistory ? Number(hs.archived_notices) + (hasOlder ? Number(hso.archived_notices) : 0) : 0);
  const totalLatestArchived = mirroredHistory
    ? Number(mirroredHistory.archived_latest_versions ?? 0)
    : (hasHistory && typeof hs.latest_versions === "number"
        ? Number(hs.latest_versions) + (hasOlder && typeof hso.latest_versions === "number" ? Number(hso.latest_versions) : 0)
        : (hs.latest_versions ?? null));
  const cutoffDate = mirroredHistory
    ? (mirroredHistory.retention_cutoff_posted_date ?? null)
    : ((hasOlder && hso.retention_cutoff_posted_date) ? hso.retention_cutoff_posted_date : (hs.retention_cutoff_posted_date ?? null));
  const earliestDate = mirroredHistory
    ? (mirroredHistory.earliest_posted_date ?? null)
    : ((hasOlder && hso.earliest_posted_date) ? hso.earliest_posted_date : (hs.earliest_posted_date ?? null));
  const windowText = mirroredHistory
    ? (mirroredHistory.retention_window ?? "6 years rolling")
    : (isSixYear ? "6 years rolling" : (hs.retention_window ?? "3 years rolling"));
  const cleanMirrored = mirroredHistory
    ? (({shard_bounds: _sb, ...rest}) => rest)(mirroredHistory)
    : null;
  const histObj = cleanMirrored ?? {
    retention_window: windowText,
    retention_cutoff_posted_date: cutoffDate,
    archived_notices: totalArchived,
    archived_latest_versions: totalLatestArchived,
    earliest_posted_date: earliestDate,
    latest_posted_date: hs.latest_posted_date ?? null,
    loaded_at: hs.loaded_at ?? null,
    in_place_changes_tracked_since: hs.changes_tracked_since ?? null,
    logged_changes_count: hs.logged_changes_count ?? 0,
  };
  return {
    ...freshness,
    status: freshness.stale ? "stale" : incomplete ? "load_incomplete" : "current",
    api_key_required: false,
    file_date: s.file_date,
    ...(incomplete ? {load_incomplete: incomplete} : {}),
    file_age_days: ageDays,
    loaded_at: s.loaded_at,
    active_notices: s.notices,
    latest_versions: s.latest_versions,
    by_notice_type: s.by_notice_type,
    last_load: {added: s.added, updated: s.updated, removed: s.removed, skipped_past_archive_date: s.skipped_past_archive_date},
    ...(hasHistory ? {history: histObj} : {}),
    refresh: "SAM.gov publishes contract opportunities and exclusions once a day. This server checks for a new opportunity file about every two hours. Entity registrations come from SAM.gov's monthly public file, with registrations SAM.gov changed since updated daily from its Entity Management API (entities.updates_through names the last day applied); exclusions come from SAM.gov's daily public exclusions file. Both are checked every two hours. You can check as often as you like, but searches return the same results until the next update loads; loaded_at shows when each came in.",
    coverage: hasHistory
      ? `Active notices plus a rolling ${isSixYear ? "6-year" : "3-year"} archive of archived notices (posted since ${cutoffDate ?? (isSixYear ? "6 years ago" : "3 years ago")}), plus tracked field, description, and version-to-version changes since ${histObj.in_place_changes_tracked_since ?? s.file_date}. Includes a rolling 90-day window of extracted text from public active SAM.gov PDF, Word, Excel, PowerPoint (.pptx), RTF, text and ZIP attachments (including OCR on scanned PDFs) via get_opportunity (see attachments for its freshness and what is still being read); external-portal notices (such as Navy PIEE/NECO or DLA DIBBS), Login.gov/CUI-restricted attachments, and notices older than the rolling ${isSixYear ? "6-year" : "3-year"} window (unless still active on SAM.gov) are not included. Pages read by OCR are labeled; checked boxes on flattened forms such as SF 30, SF 1449 and DD 254 are not read. Always confirm official solicitation documents on SAM.gov. active_notices counts every listed version of active amended notices; latest_versions and by_notice_type count only the latest active version of each.`
      : "Active notices only, including notices posted in earlier fiscal years that remain active. This is not a complete historical archive; archived notices and attachments are not included. active_notices counts every listed version of amended notices; latest_versions and by_notice_type count only the latest version of each.",
    source: hasHistory ? ARCHIVED_SOURCE : SOURCE,
    source_url: s.source_url,
  };
}

/** get_data_status while the origin server's vendor and exclusion copies cannot be read: the opportunity and
 *  attachment parts, which live elsewhere, with the rest marked unavailable. The notes' "temporarily unavailable"
 *  keeps the answer out of the answer cache. */
export async function getPartialDataStatus(db: Database, args: Args, now = new Date(), historyDb?: Database, historyDbOlder?: Database, attachmentsR2?: AttachmentsBucket): Promise<Row> {
  const [archiveUp, attachments] = await Promise.all([
    historyDb ? archiveReachable(historyDb) : Promise.resolve(true),
    attachmentsR2 ? attachmentCoverage(attachmentsR2) : Promise.resolve(undefined),
  ]);
  const opportunities: Row = await getDataStatus(db, args, now, historyDb, historyDbOlder).catch(error => {
    if (error instanceof HistoryOriginError) return getDataStatus(db, args, now);
    throw error;
  });
  const down = (what: string) => ({available: false, status: "unavailable", notes: [`${what} is temporarily unavailable.`]});
  return {
    ...opportunities,
    ...(opportunities.history && !archiveUp ? {history: {...opportunities.history, available: false}} : {}),
    entities: down("Vendor registration search (search_entities)"),
    exclusions: down("Exclusions search (search_exclusions)"),
    ...(attachments ? {attachments} : {}),
    degraded: true,
    notes: [
      `Vendor registration and exclusions searches are temporarily unavailable.${archiveUp ? "" : " So is the 6-year archive of older notices."} Active notices still work.`,
      ...((opportunities.notes as string[] | undefined) ?? []),
      ...(attachments && attachments.stale ? (attachments.notes as string[]) : []),
    ],
  };
}

/** How long get_data_status waits to hear what attachment search covers. */
const SEARCH_COVERAGE_MS = 2_000;
/** The attachments part of get_data_status, with what search_attachments can look in. */
async function attachmentCoverageWithSearch(bucket: AttachmentsBucket, indexDb: Database | undefined): Promise<Row> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const [coverage, held] = await Promise.all([attachmentCoverage(bucket), Promise.race([
    attachmentIndexCoverage(indexDb), new Promise<null>(resolve => {timer = setTimeout(() => resolve(null), SEARCH_COVERAGE_MS);}),
  ]).finally(() => clearTimeout(timer))]);
  if (held?.state !== "ok") return {...coverage, search: {available: false, note: ATTACHMENT_SEARCH_UNAVAILABLE}};
  const {state: _, ...counts} = held;
  return {...coverage, search: {available: true, ...counts, note: "search_opportunities and summarize_opportunities do not match keywords against attachments; search_attachments does, for one notice or across notices."}};
}

export const HANDLERS: Record<string, (db: Database, args: Args, entityDb?: Database, nameIndexDb?: Database, historyDb?: Database, historyDbOlder?: Database, attachmentsR2?: AttachmentsBucket, exclusionDb?: Database, attachmentIndex?: Database) => Promise<unknown>> = {
  search_opportunities: (db, args, _entityDb, _nameIndexDb, historyDb, historyDbOlder) => searchOpportunities(db, args, new Date(), historyDb, historyDbOlder),
  get_opportunity: (db, args, _entityDb, _nameIndexDb, historyDb, historyDbOlder, attachmentsR2) => getOpportunities(db, args, new Date(), historyDb, historyDbOlder, attachmentsR2),
  search_attachments: (db, args, _entityDb, _nameIndexDb, historyDb, historyDbOlder, attachmentsR2, _exclusionDb, attachmentIndex) => searchAttachments(db, args, new Date(), historyDb, historyDbOlder, attachmentsR2, attachmentIndex),
  summarize_opportunities: (db, args, _entityDb, _nameIndexDb, historyDb, historyDbOlder) => summarizeOpportunities(db, args, new Date(), historyDb, historyDbOlder),
  get_data_status: async (db, args, entityDb, _nameIndexDb, historyDb, historyDbOlder, attachmentsR2, exclusionDb, attachmentIndex) => {
    const [opportunities, publicFiles, attachments] = await Promise.all([getDataStatus(db, args, new Date(), historyDb, historyDbOlder), getPublicDataStatus(entityDb!, new Date(), exclusionDb),
      attachmentsR2 ? attachmentCoverageWithSearch(attachmentsR2, attachmentIndex) : Promise.resolve(undefined)]);
    const staleFiles = [publicFiles.entities, publicFiles.exclusions].filter(file => file.stale);
    const stale = opportunities.stale || staleFiles.length > 0;
    // Attachment freshness and coverage; a stale or unhealthy extraction adds its notes but does not mark the
    // opportunity files stale (they load separately).
    const attachmentNotes = attachments && attachments.stale ? (attachments.notes as string[]) : [];
    return {...opportunities, ...publicFiles, ...(attachments ? {attachments} : {}), stale,
      status: stale ? "stale" : opportunities.status,
      notes: [...opportunities.notes, ...staleFiles.flatMap(file => file.notes ?? []), ...attachmentNotes]};
  },
  search_entities: (db, args, _entityDb, nameIndexDb) => searchEntities(db, args, new Date(), nameIndexDb),
  search_exclusions: (db, args, _entityDb, nameIndexDb) => searchExclusions(db, args, new Date(), nameIndexDb),
};
