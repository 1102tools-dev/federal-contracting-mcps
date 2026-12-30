import {dataFreshness, noMatchSummary} from "./data-freshness.ts";
import {fastGlobPredicate, foldedIndexUsable, foldedNameIndex, normalizedName, nameWords, possibleNameMatches, nameIndexCandidates, nameIndexMatches, queryWords, spacedSQL, wordGlob, wordsSQL, wordsTrigramMatch, type FoldedNameIndex, type NameIndexCandidates} from "./name-matching.ts";
import {ToolError, type Database} from "./public-types.ts";
import {entityCaveats} from "./entity-tools.ts";
import {batchRequest, runBatch, MAX_BATCH_NAMES, MAX_BATCH_UEIS, type BatchSpec} from "./batch.ts";

type Args = Record<string, unknown>;
type Row = Record<string, any>;

const CAVEATS = [
  "Results come from the SAM.gov public exclusions extract, not a live SAM.gov clearance check. Confirm current exclusion status on SAM.gov before relying on these results.",
  "No matches means no matching records in this public file; it does not establish eligibility or responsibility. Names can match different people or organizations; compare identifiers and addresses.",
  "This public snapshot is not a complete exclusion history; inactive or terminated historical records may be absent. Check exclusionActions.listOfActions[].recordStatus and the activation and termination dates for any returned record; an exclusion record alone does not establish that an exclusion is currently in effect.",
];

export const EXCLUSION_TOOL = {
  name: "search_exclusions",
  description: "Check SAM.gov public exclusion/debarment records by UEI, CAGE, or name. To check a vendor list, pass ueis (up to 50) or entity_names (up to 10) in one call instead of one call per vendor. Filters combine. Searches the dated public extract, which is not a complete exclusion history; inactive or terminated historical records may be absent. Every result identifies the source file and date. No matches in the extract is not a live clearance or eligibility determination; confirm current status on SAM.gov.",
  inputSchema: {
    type: "object",
    properties: {
      uei: {type: "string", pattern: "^[A-Za-z0-9]{12}$", description: "12-character Unique Entity ID; exact match."},
      ueis: {type: "array", items: {type: "string", pattern: "^[A-Za-z0-9]{12}$"}, minItems: 1, maxItems: MAX_BATCH_UEIS, description: `Several UEIs in one call (up to ${MAX_BATCH_UEIS}), e.g. a vendor list; each is checked separately and answered in order under lookups. Use instead of uei.`},
      cage_code: {type: "string", pattern: "^[A-Za-z0-9]{5}$", description: "5-character CAGE; exact match."},
      entity_name: {type: "string", maxLength: 200, description: "Partial firm or individual name; punctuation, spacing, ampersands and common company suffixes are normalized, including first/middle/last names. totalRecords counts records whose own name has every word of the query as a whole word, in any order (as SAM.gov counts). Partial-word matches (a short name or acronym matches at the start of a word) and records matching only through cross-reference (\"also\") names are listed after them, marked matchedOn, and counted in partialWordMatches and crossReferenceMatches; listedRecords counts the whole list that page and size walk. A person's name may be written last name first (\"Doe, John\" or \"Doe John\"). Zero results include separately labeled possible name matches; names alone do not confirm identity."},
      entity_names: {type: "array", items: {type: "string", maxLength: 200}, minItems: 1, maxItems: MAX_BATCH_NAMES, description: `Several names in one call (up to ${MAX_BATCH_NAMES}); each is searched like entity_name and answered in order under lookups, with the other filters applied to every name. Use instead of entity_name.`},
      classification: {type: "string", enum: ["Firm", "Individual", "Vessel", "Special Entity Designation"]},
      exclusion_program: {type: "string", enum: ["Reciprocal", "NonProcurement", "Procurement"]},
      excluding_agency_code: {type: "string", maxLength: 100},
      state_province: {type: "string", maxLength: 100},
      country: {type: "string", pattern: "^[A-Za-z]{3}$", description: "3-character ISO alpha-3 country code, e.g. USA."},
      page: {type: "integer", minimum: 0, maximum: 1000, default: 0},
      size: {type: "integer", minimum: 1, maximum: 100, default: 10},
    },
    additionalProperties: false,
  },
  annotations: {title: "Search Exclusions", readOnlyHint: true, destructiveHint: false, openWorldHint: false},
};

function text(args: Args, key: string, maximum = 200): string | undefined {
  const value = args[key];
  if (value === undefined || value === null) return undefined;
  if (typeof value !== "string") throw new ToolError(`${key} must be a string.`);
  if (/[\u0000-\u001f\u007f]/.test(value)) throw new ToolError(`${key} contains a control character. Remove the offending character and retry.`);
  const result = value.trim();
  if (!result) throw new ToolError(`${key} cannot be empty.`);
  if (result.length > maximum) throw new ToolError(`${key} is longer than ${maximum} characters.`);
  return result;
}

function integer(args: Args, key: string, fallback: number, minimum: number, maximum: number): number {
  const value = args[key] ?? fallback;
  if (typeof value !== "number" || !Number.isInteger(value) || value < minimum || value > maximum) {
    throw new ToolError(`${key} must be a whole number from ${minimum} to ${maximum}.`);
  }
  return value;
}

function code(args: Args, key: string, length: number): string | undefined {
  const value = text(args, key)?.toUpperCase();
  if (value && !new RegExp(`^[A-Z0-9]{${length}}$`).test(value)) {
    throw new ToolError(`${key} must be ${length} uppercase alphanumeric characters.`);
  }
  return value;
}

function choice(args: Args, key: string, allowed: string[]): string | undefined {
  const value = text(args, key);
  if (!value) return undefined;
  const match = allowed.find(a => a.toLowerCase() === value.toLowerCase());
  if (!match) throw new ToolError(`${key} must be one of: ${allowed.join(", ")}.`);
  return match;
}

const COMPANY_WORDS = new Set(["inc", "incorporated", "llc", "corp", "corporation", "co", "company", "ltd", "limited", "lp", "llp", "pllc", "pc", "and", "associates", "group", "the"]);
const PERSON_SUFFIXES = new Set(["jr", "sr", "ii", "iii", "iv", "v"]);
/** "Last, First Middle" (the usual way lists write a person) as "First Middle Last", or undefined when the
 *  name is not in that form. The stored exclusion names are "First Middle Last", so a search for
 *  "Jones, Robert Edward" found nothing and said "No record matched" for an active exclusion of
 *  Robert Edward Jones (December 2026). Company names with a comma ("Acme, Inc.") are left alone. */
export function reorderedPersonName(name: string): string | undefined {
  const parts = name.split(",").map(p => p.trim());
  if (parts.length < 2 || parts.length > 3 || parts.some(p => !p)) return undefined;
  const words = (p: string) => p.split(/\s+/).filter(Boolean);
  const bare = (w: string) => w.toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
  const last = words(parts[0]), given = words(parts[1]), tail = parts[2] ? words(parts[2]) : [];
  if (!last.length || last.length > 3 || !given.length || given.length > 4) return undefined;
  if (tail.some(w => !PERSON_SUFFIXES.has(bare(w)))) return undefined;
  if ([...last, ...given].some(w => COMPANY_WORDS.has(bare(w)))) return undefined;
  // Jr./Sr. are dropped: the file keeps them in a separate suffix field, so "First Last" alone matches.
  const first = given.filter(w => !PERSON_SUFFIXES.has(bare(w)));
  if (!first.length || !first.some(w => /\p{L}/u.test(w))) return undefined;
  return [...first, ...last].join(" ");
}

/** "Doe John" (a person's name, last name first, no comma) as "John Doe", or undefined when the name is not two
 *  plain words. Only the comma form was read as "Last, First", so "Doe John" missed John Doe (December 2026). The
 *  swapped order is searched in individuals' own names and in cross-reference names (people listed on a record), and
 *  ranks below the name as typed, so company names keep their precision (no firm is searched as "Group Acme"). */
export function swappedPersonName(name: string): string | undefined {
  if (name.includes(",")) return undefined;
  const words = name.trim().split(/\s+/).filter(Boolean);
  if (words.length !== 2) return undefined;
  const bare = (w: string) => w.toLowerCase().replace(/[^\p{L}]/gu, "");
  if (words.some(w => !/^\p{L}[\p{L}'’.-]*$/u.test(w) || bare(w).length < 2 || COMPANY_WORDS.has(bare(w)) || PERSON_SUFFIXES.has(bare(w)))) return undefined;
  if (bare(words[0]) === bare(words[1])) return undefined;
  return `${words[1]} ${words[0]}`;
}

/** Whether a name must match at the start of a word: a single short word or acronym ("ZTE", "IBM", "KBR", or up to
 *  6 letters typed in capitals, like "SMIC"). Matching its letters anywhere in the name with the spaces removed made
 *  "ZTE" match "HERNANDEZ TERRY" (26 records against SAM.gov's 1, December 2026). */
export function wordStartName(name: string): boolean {
  const words = nameWords(name), key = [...normalizedName(name)];
  if (words.length !== 1) return false;
  const letters = name.replace(/[^\p{L}]/gu, "");
  return key.length <= 4 || (key.length <= 6 && letters.length > 0 && letters === letters.toUpperCase());
}

/** The company suffixes of a name as typed ("LLC", "L.L.C."; those nameWords drops, not "the") and its other words. */
function companySuffixes(name: string): {suffixes: string[]; words: string[]} {
  const parts = name.split(/[\s,]+/).filter(Boolean);
  const dropped = parts.filter(p => /[\p{L}\p{N}]/u.test(p) && !nameWords(p).length);
  const suffixes = [...new Set(dropped.filter(p => p.toLowerCase() !== "the"))];
  return {suffixes, words: suffixes.length ? queryWords(parts.filter(p => !dropped.includes(p)).join(" ")) : []};
}

/** name_index_status kind the loaders write beside "exclusions" once the exclusions' name index also holds each
 *  record's cross-reference ("also") names. An index without it cannot find a record by those names. */
export const EXCLUSION_XREF_MARKER = "exclusions_xref";
/** A record's cross-reference names (the public file's "(also A, B)") without the "(also " wrapper. */
const XREF_SQL = "replace(json_extract(exclusions.record_json, '$.publicExtract.crossReference'), '(also ', '')";
const FML_SQL = "coalesce(exclusions.first_name, '') || ' ' || coalesce(exclusions.middle_name, '') || ' ' || coalesce(exclusions.last_name, '')";
const FL_SQL = "coalesce(exclusions.first_name, '') || ' ' || coalesce(exclusions.last_name, '')";
/** All of a record's own name fields, for the whole-word test. */
const WORDS_SQL = "coalesce(exclusions.name, '') || ' ' || coalesce(exclusions.first_name, '') || ' ' || coalesce(exclusions.middle_name, '') || ' ' || coalesce(exclusions.last_name, '') || ' ' || coalesce(exclusions.suffix, '')";
/** name_rank: 0-2 the record's own name holds every word of the query as a whole word (counted in totalRecords,
 *  as SAM.gov's exclusion name search counts); 3 its name matches only partly (letters inside longer words or run
 *  together); 4 only its cross-reference names match. */
const DIRECT_MAX_RANK = 2;
const PARTIAL_RANK = 3;
const XREF_RANK = 4;

const US_STATES: Record<string, string> = {
  "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO", "connecticut": "CT",
  "delaware": "DE", "district of columbia": "DC", "washington dc": "DC", "washington d c": "DC", "florida": "FL", "georgia": "GA",
  "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
  "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO",
  "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
  "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
  "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
  "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY", "puerto rico": "PR", "guam": "GU",
  "us virgin islands": "VI", "virgin islands": "VI", "american samoa": "AS", "northern mariana islands": "MP",
};
const USPS_CODES = new Set([...Object.values(US_STATES), "AA", "AE", "AP", "FM", "MH", "PW"]);
/** The file stores U.S. states as 2-letter USPS codes (TX), so a search for "Texas" matched nothing and said
 *  "No record matched" for an exclusion in Texas (December 2026: "Robert Edward Jones" with state "Texas").
 *  Returns the code for a U.S. state or territory name, or undefined. */
export function usStateCode(value: string): string | undefined {
  return US_STATES[value.toLowerCase().replace(/[.,]/g, " ").replace(/\s+/g, " ").trim()];
}
const AGENCY_CODE_HINT = "Codes in the file include HHS, OPM, OFAC, DOJ, HUD, EPA, ICE, DLA, USN (Navy), USA (Army), USAF (Air Force), FEMA, DOI, SBA, DOL, CBP, TREAS, DOS, VA and USAID.";

/** extract_status columns only the origin copy's loader keeps, for its entity updates. On the exclusions row they
 *  mean nothing, and get_data_status should show the same exclusion status from either copy. */
const ORIGIN_ENTITY_COLUMNS = ["base_sha256", "api_rows", "updates_through", "api_backfill_at"];
/** Columns left out of get_data_status. database_bytes and load_seconds were the retired D1 copy's database size
 *  and load time, and the origin copy carried them over unchanged (December 2026: 4.36 GB on both rows, while the
 *  one origin file holding entities and exclusions together was about 5 GB), so they were wrong figures. */
const HIDDEN_STATUS_COLUMNS = ["database_bytes", "load_seconds"];
/** Skipped source records whose registration is not in the copy at all. A record SAM.gov's API has since supplied
 *  (or a daily API update that could not be read, where the older version stays) is not missing. */
const MISSING_QUARANTINE_SQL = "SELECT COUNT(*) AS missing FROM entity_quarantine q WHERE NOT EXISTS (SELECT 1 FROM entities e WHERE e.uei = q.uei)";
const STATUS_SQL = "SELECT s.*, EXISTS(SELECT 1 FROM public_refresh_runs r WHERE r.kind=s.kind AND r.state='applying') AS refreshing FROM extract_status s WHERE kind IN (?) ORDER BY kind";
/** Entities from db; exclusions from exclusionDb when they are read from another copy (the origin's or D1's,
 *  each switched separately), else from db too. */
export async function getPublicDataStatus(db: Database, now = new Date(), exclusionDb?: Database) {
  const read = (source: Database, kinds: string[]) =>
    source.prepare(STATUS_SQL.replace("?", kinds.map(() => "?").join(", "))).bind(...kinds).all<Row>().then(r => r.results);
  const rows = !exclusionDb || exclusionDb === db
    ? await read(db, ["entities", "exclusions"])
    : (await Promise.all([read(db, ["entities"]), read(exclusionDb, ["exclusions"])])).flat();
  const entityRow = rows.find(row => row.kind === "entities");
  // Counted only when the source skipped records; unreadable here, the old count stands (it can only overstate).
  const skippedRows = Number(entityRow?.quarantined_rows ?? entityRow?.rejected_rows ?? 0);
  let missing = 0;
  if (skippedRows > 0) {
    try {missing = Number((await db.prepare(MISSING_QUARANTINE_SQL).bind().all<Row>()).results[0]?.missing ?? 0);}
    catch {missing = skippedRows;}
  }
  const status = (kind: string) => {
    const found = rows.find(row => row.kind === kind);
    const hidden = kind === "exclusions" ? [...ORIGIN_ENTITY_COLUMNS, ...HIDDEN_STATUS_COLUMNS] : HIDDEN_STATUS_COLUMNS;
    const row = found && Object.fromEntries(Object.entries(found).filter(([key]) => !hidden.includes(key)));
    // The origin's entity copy is updated daily: its freshness is the last SAM.gov day applied.
    const updatesThrough = kind === "entities" && typeof row?.updates_through === "string" ? row.updates_through : null;
    const freshness = updatesThrough ? dataFreshness("entity_updates", updatesThrough, now) : dataFreshness(kind as "entities" | "exclusions", row?.file_date, now);
    const caveats = entityCaveats(updatesThrough, {fileDate: row?.file_date, backfillAt: row?.api_backfill_at});
    const notes = [...freshness.notes, ...(kind === "entities" ? [...caveats, ...(missing > 0 ? [`${missing} malformed source ${missing === 1 ? "row was" : "rows were"} quarantined and ${missing === 1 ? "is" : "are"} missing here; coverage is incomplete.`] : [])] : [...CAVEATS])];
    if (row?.refreshing) notes.push(kind === "entities"
      ? "SAM.gov public entity data is refreshing; try again in about 30 minutes. The listed source describes the last completed refresh."
      : "SAM.gov public exclusions data is refreshing; try again in about 10 minutes. The listed source describes the last completed refresh.");
    return row ? {...row, ...freshness, available: !row.refreshing, notes, ...(row.refreshing ? {status: "refreshing"} : {})} : {...freshness, available: false, kind, file_name: null, file_date: null, row_count: 0, notes};
  };
  return {entities: status("entities"), exclusions: status("exclusions")};
}

/** Preserve parser-provided API-style fields; fallback only for scalar-only rows. */
function record(row: Row) {
  if (row.record_json) {
    const parsed = JSON.parse(row.record_json);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("Invalid stored exclusion record");
    return parsed;
  }
  return {
    exclusionIdentification: {
      ueiSAM: row.uei, cageCode: row.cage_code, entityName: row.name,
      firstName: row.first_name, middleName: row.middle_name, lastName: row.last_name, suffix: row.suffix,
    },
    exclusionDetails: {
      classificationType: row.classification, exclusionType: row.exclusion_type,
      exclusionProgram: row.exclusion_program, excludingAgencyCode: row.excluding_agency_code,
      ...(row.excluding_agency_name ? {excludingAgencyName: row.excluding_agency_name} : {}),
    },
    exclusionPrimaryAddress: {
      addressLine1: row.address_line_1, addressLine2: row.address_line_2,
      city: row.city, stateOrProvinceCode: row.state, zipCode: row.zip_code, countryCode: row.country,
    },
    exclusionOtherInformation: {additionalComments: row.description},
    exclusionActions: {listOfActions: [{
      recordStatus: row.record_status, activateDate: row.activation_date,
      terminationDate: row.termination_date,
    }]},
  };
}

const EXCLUSION_BATCHES: BatchSpec[] = [
  {listKey: "ueis", singleKey: "uei", max: MAX_BATCH_UEIS, what: "UEI"},
  {listKey: "entity_names", singleKey: "entity_name", max: MAX_BATCH_NAMES, what: "name"},
];
export async function searchExclusions(db: Database | undefined, args: Args, now = new Date(), nameIndexDb?: Database): Promise<Row> {
  const batch = batchRequest(args, EXCLUSION_BATCHES);
  if (batch) return runBatch(args, batch, (one): Promise<Row> => searchExclusions(db, one, now, nameIndexDb));
  if (!db) throw new ToolError("SAM.gov public exclusions database is not configured; no exclusion determination can be made.");
  const allowed = Object.keys(EXCLUSION_TOOL.inputSchema.properties);
  const extra = Object.keys(args).filter(k => !allowed.includes(k));
  if (extra.length) throw new ToolError(`Unknown argument${extra.length > 1 ? "s" : ""}: ${extra.join(", ")}. Allowed: ${allowed.join(", ")}.`);
  const uei = code(args, "uei", 12);
  const cage = code(args, "cage_code", 5);
  const name = text(args, "entity_name");
  const classification = choice(args, "classification", ["Firm", "Individual", "Vessel", "Special Entity Designation"]);
  const program = choice(args, "exclusion_program", ["Reciprocal", "NonProcurement", "Procurement"]);
  const agency = text(args, "excluding_agency_code", 100);
  const stateInput = text(args, "state_province", 100);
  const stateFromName = stateInput ? usStateCode(stateInput) : undefined;
  const state = stateFromName ?? stateInput;
  const country = text(args, "country")?.toUpperCase();
  if (country && !/^[A-Z]{3}$/.test(country)) throw new ToolError("country must be 3-character ISO alpha-3 (USA, CAN, GBR).");
  const indexedState = !!state && /^[A-Za-z]{2}$/.test(state);
  const page = integer(args, "page", 0, 0, 1000);
  const size = integer(args, "size", 10, 1, 100);
  // One statement snapshots rows and metadata together, even across a loader swap.
  const predicates: string[] = [];
  const values: unknown[] = [];
  let statePosition = -1;
  for (const [column, value] of [["uei", uei], ["cage_code", cage], ["classification", classification], ["exclusion_program", program], ["excluding_agency_code", agency], ["state", state], ["country", country]]) {
    if (value) {
      if (column === "state") statePosition = predicates.length;
      // Identifiers are normalized uppercase at ingestion; use their binary indexes.
      predicates.push(`${column} = ?${column === "uei" || column === "cage_code" || (column === "state" && indexedState) ? "" : " COLLATE NOCASE"}`);
      values.push(column === "state" && indexedState ? value.toUpperCase() : value);
    }
  }
  const baseWhere = [...predicates], baseValues = [...values];
  const reordered = name ? reorderedPersonName(name) : undefined;
  const swapped = name && !reordered ? swappedPersonName(name) : undefined;
  // The name as typed (and its "Last, First" reading) ranks first; "Doe John" read as "John Doe" is for individuals.
  const primaryQueries = name ? [name, ...(reordered ? [reordered] : [])] : [];
  const nameQueries = [...primaryQueries, ...(swapped ? [swapped] : [])];
  const wordStart = name ? wordStartName(name) : false;
  // The origin's copy holds its own name index: the index lookup runs inside the search query (one request).
  // The query's words in any order: SAM.gov counts "Ayvazyan Richard" as Richard Ayvazyan. The index is looked up
  // for them too (each word's own trigrams), when the name has more than one word that gives one.
  const words = name ? queryWords(name) : [];
  // "2M Solutions, LLC" and the record "2M Solutions, Inc.": not counted in totalRecords, as SAM.gov counts, but the
  // note says why instead of speaking of letters inside a longer word.
  const {suffixes, words: otherWords} = name ? companySuffixes(name) : {suffixes: [], words: []};
  const bySuffix = suffixes.length > 0 && otherWords.length > 0;
  const wordsMatch = words.length > 1 ? wordsTrigramMatch(name!) : undefined;
  const spellings: [string, string | undefined][] = [...nameQueries.map(q => [q, undefined] as [string, undefined]), ...(wordsMatch ? [[name!, wordsMatch] as [string, string]] : [])];
  const folded = nameQueries.length && nameIndexDb && nameIndexDb === db ? foldedNameIndex("exclusions", nameQueries, EXCLUSION_XREF_MARKER, wordsMatch ? [wordsMatch] : []) : undefined;
  let candidates: NameIndexCandidates | undefined;
  if (folded) { /* looked up inside the search query */ }
  else if (spellings.length === 1) candidates = await nameIndexCandidates(nameIndexDb, "exclusions", name!, EXCLUSION_XREF_MARKER);
  else if (spellings.length > 1) {
    // Both spellings must come from the same index generation; otherwise search without the index.
    const found = await Promise.all(spellings.map(([q, fts]) => nameIndexCandidates(nameIndexDb, "exclusions", q, EXCLUSION_XREF_MARKER, fts)));
    if (found.every(c => c && c.sha256 === found[0]!.sha256 && c.loadedAt === found[0]!.loadedAt)) {
      const ids = [...new Set(found.flatMap(c => JSON.parse(c!.ids) as number[]))];
      candidates = {ids: JSON.stringify(ids), sha256: found[0]!.sha256, loadedAt: found[0]!.loadedAt};
    }
  }
  /** blankState: count the records the state filter leaves out because their state is blank, or the state text is
   *  in their city field (the file has provinces swapped with cities, e.g. Shenzhen and Guangdong). */
  const runQuery = async (indexed: NameIndexCandidates | FoldedNameIndex | undefined, blankState = false) => {
    const fold = indexed && "cte" in indexed ? indexed : undefined;
    const predicates = [...baseWhere], values = [...baseValues];
    if (blankState) {
      predicates[statePosition] = `(state IS NULL OR state = '' OR city = ? COLLATE NOCASE) AND NOT coalesce(${baseWhere[statePosition]}, 0)`;
      values.splice(statePosition, 0, stateInput);
    }
    if (name) {
      // A cheap subsequence prefilter on each name and the cross-reference names; matched_keys checks exactly.
      const filters = nameQueries.flatMap(q => [["exclusions.name", q], [FML_SQL, q], [FL_SQL, q], [XREF_SQL, q]].map(([column, query]) => fastGlobPredicate(column, query)));
      if (words.length) filters.push({sql: `(${words.map(() => `lower(${WORDS_SQL}) GLOB ?`).join(" AND ")})`, values: words.map(wordGlob)});
      predicates.push(`(${filters.map(f => f.sql).join(" OR ")})`);
      for (const f of filters) values.push(...f.values);
    }
    const clause = `${predicates.join(" AND ") || "1=1"} AND NOT EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='exclusions' AND state='applying')`;
    // CROSS JOIN starts from the index candidates; D1 has no planner statistics.
    const keySource = fold ? fold.source("exclusions") : indexed ? "json_each(?) AS c CROSS JOIN exclusions ON exclusions.rowid = c.value" : "exclusions";
    if (fold) values.unshift(...fold.params);
    else if (indexed) values.unshift((indexed as NameIndexCandidates).ids);
    // The name as searched comes first (rank 0), then names starting with it (1), then "Doe John" read as "John
    // Doe" (2), then names that only contain its letters (3), then records found only through their
    // cross-reference names (4). The swapped order matches an individual's own name, or a person named in any
    // record's cross-reference names (a firm listed "also John Doe"). Listed A to Z alone, "ZTE" (December 2026)
    // showed "ENRIQUE ANTONIO HERNANDEZ TERRY" and "EYVAZ TECHNIC" first and ZTE Corporation's active exclusion on page 3.
    const nameColumns = ["n", "fml", "fl"];
    const compact = (c: string) => `replace(${c}, ' ', '')`;
    const rankValues: unknown[] = [];
    const nameHit = (query: string) => {
      const key = normalizedName(query);
      rankValues.push(...nameColumns.map(() => wordStart && query === name ? ` ${key}` : key));
      return nameColumns.map(c => wordStart && query === name ? `instr(${c}, ?) > 0` : `instr(${compact(c)}, ?) > 0`).join(" OR ");
    };
    // A cross-reference lists several names: the match must start at a word, as well as be in the names run together.
    const xrefHit = (query: string) => {rankValues.push(` ${nameWords(query)[0]}`, normalizedName(query)); return `instr(x, ?) > 0 AND instr(${compact("x")}, ?) > 0`;};
    const individual = "cls = 'Individual' COLLATE NOCASE";
    const keys = [...new Set(primaryQueries.map(normalizedName))];
    // Every word of the query, as a whole word of the record's own name, in any order.
    const direct = () => {rankValues.push(...words.map(w => ` ${w} `)); return `(${words.length ? words.map(() => "instr(w, ?) > 0").join(" AND ") : "0"})`;};
    let rank = `CASE WHEN ${direct()} AND (${nameColumns.map(c => `${compact(c)} IN (${keys.map(() => "?").join(", ")})`).join(" OR ")}) THEN 0`;
    rankValues.push(...nameColumns.flatMap(() => keys));
    rank += `\n      WHEN ${direct()} AND (${nameColumns.flatMap(c => keys.map(() => `instr(${compact(c)}, ?) = 1`)).join(" OR ")}) THEN 1`;
    rankValues.push(...nameColumns.flatMap(() => keys));
    rank += `\n      WHEN ${direct()} THEN ${DIRECT_MAX_RANK}`;
    const nameHits = () => [...primaryQueries.map(q => `(${nameHit(q)})`), ...(swapped ? [`(${individual} AND (${nameHit(swapped)}))`] : [])].join(" OR ");
    rank += `\n      WHEN ${nameHits()} THEN ${PARTIAL_RANK} ELSE ${XREF_RANK} END`;
    if (bySuffix) rankValues.push(...otherWords.map(w => ` ${w} `));
    const suffixColumn = bySuffix ? `, (${otherWords.map(() => "instr(w, ?) > 0").join(" AND ")}) AS other_words` : "";
    const anyHit = `${direct()} OR ${nameHits()} OR ${[...primaryQueries.map(q => `(${xrefHit(q)})`), ...(swapped ? [`(${xrefHit(swapped)})`] : [])].join(" OR ")}`;
    const spelled = nameQueries.join(" ");
    const matching = name ? `matched_names AS MATERIALIZED (SELECT exclusions.rowid AS matched_rowid, exclusions.classification AS cls, ${spacedSQL("exclusions.name", spelled)} AS n, ${spacedSQL(FML_SQL, spelled)} AS fml, ${spacedSQL(FL_SQL, spelled)} AS fl, ${spacedSQL(XREF_SQL, spelled)} AS x, ${wordsSQL(WORDS_SQL, spelled)} AS w FROM ${keySource} WHERE ${clause}),
      matched_keys AS MATERIALIZED (SELECT matched_rowid, ${rank} AS name_rank${suffixColumn} FROM matched_names WHERE ${anyHit}),
      matches AS NOT MATERIALIZED (SELECT k.name_rank${bySuffix ? ", k.other_words" : ""}, exclusions.rowid AS matched_rowid, exclusions.* FROM matched_keys k JOIN exclusions ON exclusions.rowid = k.matched_rowid)` : `matches AS NOT MATERIALIZED (SELECT exclusions.rowid AS matched_rowid, exclusions.* FROM exclusions WHERE ${clause})`;
    if (name) values.push(...rankValues);
    const unfiltered = !name && baseWhere.length === 0;
    const countsCte = unfiltered
      ? ""
      : name
        ? `, counts AS MATERIALIZED (SELECT COALESCE(SUM(name_rank <= ${DIRECT_MAX_RANK}), 0) AS total_records, COALESCE(SUM(CASE WHEN name_rank <= ${DIRECT_MAX_RANK} AND record_status = 'Active' COLLATE NOCASE THEN 1 ELSE 0 END), 0) AS active_records, COALESCE(SUM(name_rank = ${PARTIAL_RANK}), 0) AS partial_records, COALESCE(SUM(name_rank = ${XREF_RANK}), 0) AS xref_records${bySuffix ? `, COALESCE(SUM(name_rank = ${PARTIAL_RANK} AND other_words), 0) AS suffix_records` : ""}, COUNT(*) AS listed_records FROM matches)`
        : `, counts AS MATERIALIZED (SELECT COUNT(*) AS total_records, COALESCE(SUM(CASE WHEN record_status = 'Active' COLLATE NOCASE THEN 1 ELSE 0 END), 0) AS active_records FROM matches)`;
    const totalExpr = unfiltered ? "s.row_count AS total_records" : "(SELECT total_records FROM counts) AS total_records";
    const activeExpr = unfiltered ? "NULL AS active_records" : "(SELECT active_records FROM counts) AS active_records";
    const result = (await db.prepare(`WITH ${fold ? `${fold.cte}, ` : ""}${matching},
      selected AS (SELECT e.*${name ? ", k.name_rank AS name_rank" : ""} FROM (SELECT matched_rowid${name ? ", name_rank" : ""} FROM matches ORDER BY ${name ? "name_rank, " : ""}name COLLATE NOCASE, exclusion_id LIMIT ? OFFSET ?) k JOIN exclusions e ON e.rowid = k.matched_rowid ORDER BY ${name ? "k.name_rank, " : ""}e.name COLLATE NOCASE, e.exclusion_id)${countsCte}
      SELECT (SELECT json_group_array(json_object('row', json_object(
        'exclusion_id', exclusion_id, 'uei', uei, 'cage_code', cage_code, 'name', name,
        'first_name', first_name, 'middle_name', middle_name, 'last_name', last_name, 'suffix', suffix,
        'classification', classification, 'exclusion_type', exclusion_type, 'exclusion_program', exclusion_program,
        'excluding_agency_code', excluding_agency_code, 'excluding_agency_name', excluding_agency_name,
        'record_status', record_status, 'activation_date', activation_date, 'termination_date', termination_date,
        'creation_date', creation_date, 'last_update_date', last_update_date,
        'address_line_1', address_line_1, 'address_line_2', address_line_2, 'city', city, 'state', state,
        'zip_code', zip_code, 'country', country, 'description', description, 'record_json', record_json${name ? ", 'name_rank', name_rank" : ""}))) FROM selected) AS records,
      ${totalExpr},
      ${activeExpr},${name ? "\n      (SELECT xref_records FROM counts) AS xref_records, (SELECT partial_records FROM counts) AS partial_records, (SELECT listed_records FROM counts) AS listed_records," : ""}${bySuffix ? " (SELECT suffix_records FROM counts) AS suffix_records," : ""}
      EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='exclusions' AND state='applying') AS refreshing,
      ${fold ? `${fold.columns}, ` : ""}s.* FROM extract_status s WHERE kind = 'exclusions'`).bind(...values, blankState ? 0 : size, blankState ? 0 : page * size).all<Row>()).results[0];
    return result;
  };
  let indexUsed: NameIndexCandidates | FoldedNameIndex | undefined = folded ?? candidates;
  let result = await runQuery(indexUsed);
  // Used only when the index's candidates were complete and built from the snapshot read; otherwise without it.
  if (folded ? !foldedIndexUsable(folded, result) : !nameIndexMatches(candidates, result)) result = await runQuery(indexUsed = undefined);
  if (result?.refreshing) throw new ToolError("SAM.gov public exclusions data is refreshing. Try again in about 10 minutes; no exclusion determination can be made until then.");
  if (!result) throw new ToolError("SAM.gov public exclusions data has not been loaded yet; no exclusion determination can be made.");
  // A free-text filter value that no record in the file uses can only ever match nothing; say so instead
  // of "No record matched", which reads as a clean exclusion check.
  // state_province matches the file's state field exactly, as SAM.gov's own search does ("Huawei" in CHN with
  // "Guangdong" is 0 records there too). Records whose state is blank, or swapped with the city, are counted.
  const left = state && statePosition >= 0 && (name || uei || cage || country) ? Number((({listed_records, total_records}) => listed_records ?? total_records)((await runQuery(indexUsed, true)) ?? {})) || 0 : 0;
  // Every record listed: the direct name matches (totalRecords) and, for a name, the partial-word and
  // cross-reference matches after them.
  const listed = Number(result.listed_records ?? result.total_records);
  if (listed === 0) {
    const checks: {sql: string; value: unknown; message: string}[] = [];
    const file = `the ${result.file_date ?? "current"} exclusions file, so this search cannot find anything and no exclusion determination can be made.`;
    if (state && !left && !(indexedState && USPS_CODES.has(state.toUpperCase()))) checks.push({
      sql: indexedState ? "state = ?" : "state = ? COLLATE NOCASE", value: indexedState ? state.toUpperCase() : state,
      message: `state_province ${JSON.stringify(stateInput)} is not used by any record in ${file} U.S. states are stored as 2-letter USPS codes (e.g. TX, VA); other countries' provinces are stored as written in the file (e.g. ONTARIO). Retry with the code, or leave state_province out.`});
    if (agency) checks.push({sql: "excluding_agency_code = ? COLLATE NOCASE", value: agency,
      message: `excluding_agency_code ${JSON.stringify(agency)} is not used by any record in ${file} ${AGENCY_CODE_HINT} Retry with a code, or leave excluding_agency_code out.`});
    if (country) checks.push({sql: "country = ? COLLATE NOCASE", value: country,
      message: `country ${JSON.stringify(country)} is not used by any record in ${file} Countries are ISO alpha-3 codes (e.g. USA, DEU for Germany, GBR for the United Kingdom). Retry with the code, or leave country out.`});
    if (checks.length) {
      const used = (await db.prepare(`SELECT ${checks.map((c, i) => `EXISTS(SELECT 1 FROM exclusions WHERE ${c.sql}) AS used_${i}`).join(", ")}`)
        .bind(...checks.map(c => c.value)).all<Row>()).results[0];
      const missing = checks.find((_, i) => !used?.[`used_${i}`]);
      if (missing) throw new ToolError(missing.message);
    }
  }
  const inputNotes = reordered ? [`The name was read as "Last, First": records named "${reordered}" were searched too, as well as "${name}".`] : [];
  if (stateFromName) inputNotes.push(`state_province ${JSON.stringify(stateInput)} was searched as ${stateFromName}, the USPS code the file uses.`);
  if (left > 0) {
    inputNotes.unshift(`${left} more ${left === 1 ? "record matches" : "records match"} the other filters but ${left === 1 ? "has" : "have"} no state/province in the file, or ${JSON.stringify(stateInput)} in the city field instead, so state_province left ${left === 1 ? "it" : "them"} out (it matches only the file's state field, as SAM.gov's search does). Leave state_province out to see ${left === 1 ? "it" : "them"}.`);
  }
  const xrefRecords = Number(result.xref_records ?? 0), partialRecords = Number(result.partial_records ?? 0);
  // Of the partial matches, those that have every word of the name but its company suffix.
  const suffixRecords = Number(result.suffix_records ?? 0), lettersRecords = partialRecords - suffixRecords;
  const records = (n: number) => `${n} ${n === 1 ? "record" : "records"}`;
  if (name) inputNotes.push(`totalRecords counts the ${records(result.total_records)} whose own name has every word of ${JSON.stringify(name)} as a whole word, in any order (as SAM.gov's exclusion name search counts). ${xrefRecords + partialRecords > 0
    ? `Listed after them and not counted in totalRecords: ${[suffixRecords ? `${records(suffixRecords)} whose name has every word except the company suffix ${suffixes.map(s => JSON.stringify(s)).join(" or ")} (partialWordMatches; matchedOn "partialWord": a different suffix, the same one written another way, or none)` : "", lettersRecords ? `${records(lettersRecords)} whose name matches only partly (partialWordMatches; matchedOn "partialWord": the letters inside a longer word or run together)` : "", xrefRecords ? `${records(xrefRecords)} found only through SAM.gov cross-reference ("also") names (crossReferenceMatches; matchedOn "crossReference"; compare identifiers and addresses before treating them as the same party)` : ""].filter(Boolean).join(", and ")}. listedRecords is all ${listed}; page and size apply to that list.`
    : "Each record is marked matchedOn \"name\"."}`);
  const possible = name && listed === 0 ? await possibleNameMatches(db, {
    table: "exclusions", kind: "exclusions", columns: ["name", "coalesce(first_name, '') || ' ' || coalesce(middle_name, '') || ' ' || coalesce(last_name, '')"],
    projection: ["exclusion_id", "uei", "cage_code", "name", "first_name", "middle_name", "last_name", "classification", "state", "city", "zip_code", "address_line_1"],
    where: baseWhere, values: baseValues, query: reordered ?? name, snapshot: result, nameIndexDb,
  }) : {};
  const freshness = dataFreshness("exclusions", result.file_date, now);
  return {
    ...(listed === 0 ? {summary: noMatchSummary(result.file_date)} : {}),
    ...possible,
    ...freshness,
    totalRecords: result.total_records,
    ...(name ? {partialWordMatches: partialRecords, crossReferenceMatches: xrefRecords, listedRecords: listed} : {}),
    excludedEntity: JSON.parse(result.records).map((item: {row: Row}) => {
      const found = record(item.row);
      if (!name) return found;
      const rank = Number(item.row.name_rank);
      if (rank === XREF_RANK) return {...found, matchedOn: "crossReference", matchedName: found?.publicExtract?.crossReference ?? null};
      return {...found, matchedOn: rank === PARTIAL_RANK ? "partialWord" : "name"};
    }),
    page, size,
    // For a name search: active records among the direct name matches (those totalRecords counts).
    ...(result.active_records !== null && result.active_records !== undefined ? {activeRecordsInFile: result.active_records} : {}),
    source: "SAM.gov public Exclusions/Public V2 extract",
    file_name: result.file_name, file_date: result.file_date, data_as_of: result.file_date,
    loaded_at: result.loaded_at,
    notes: [...inputNotes, ...freshness.notes, ...CAVEATS],
  };
}
