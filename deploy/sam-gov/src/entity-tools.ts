import {dataFreshness, easternDate, entityNoMatchSummary} from "./data-freshness.ts";
import {compactSQL, fastGlobPredicate, foldedIndexUsable, foldedNameIndex, normalizedName, namePredicate, possibleNameMatches, nameIndexCandidates, nameIndexMatches, type FoldedNameIndex, type NameIndexCandidates} from "./name-matching.ts";
import type {Database, Statement} from "./public-types.ts";
import {EntityOriginError} from "./entity-origin.ts";
import {ToolError, unknownStateCodeError} from "./public-types.ts";
import {BUSINESS, SBA, COMMON_BUSINESS_CODES} from "./entity-business-codes.ts";
import {batchRequest, runBatch, MAX_BATCH_NAMES, MAX_BATCH_UEIS, type BatchSpec} from "./batch.ts";

type Args = Record<string, unknown>;
type Row = Record<string, any>;
export const ENTITY_CAVEATS = [
  "Entities who opted out of public display are not included here. No match does not establish that an entity is unregistered.",
  "Confirm current registration status on SAM.gov before relying on this monthly public extract.",
  "Active means the registration is active in this file, not that an SBA certification is current. SBA codes can remain after an 8(a) certification exit date; check certificationExitDate and confirm current certification with SBA before relying on it.",
];
/** The caveats for the origin server's copy: SAM.gov's monthly public file, with SAM.gov's API record for every
 *  registration SAM.gov changed since, through updatesThrough. Only after a full API refresh (backfillAt) is every
 *  active registration SAM.gov's API record; until then the rest, SBA certifications and some business types
 *  included, are as of the monthly file (December 2026: about 57,000 of 913,000 rows came from the API). */
export function entityCaveats(updatesThrough?: string | null, base: {fileDate?: string | null, backfillAt?: string | null} = {}): string[] {
  if (!updatesThrough) return ENTITY_CAVEATS;
  return [ENTITY_CAVEATS[0],
    base.backfillAt
      ? `Registrations come from SAM.gov's Entity Management API, updated daily through ${updatesThrough} (SAM.gov's US Eastern date), over SAM.gov's monthly public file. Confirm current registration status on SAM.gov before relying on it.`
      : `Registrations SAM.gov changed since its ${base.fileDate ?? "latest"} monthly public file are updated daily from its Entity Management API, through ${updatesThrough} (SAM.gov's US Eastern date). Other registrations, including their SBA certifications and some business types, are as of the monthly file. Confirm current registration status on SAM.gov before relying on it.`,
    ENTITY_CAVEATS[2]];
}
/** SAM.gov's monthly public file puts the latest registration submission in its "initial registration date"
 *  column (December 2026: UFB4JBAB7365 2026-04-29 in the file, first registered 2019-05-14 per SAM.gov's
 *  entity API; MVQDHZ98DDW4 2026-06-08 vs 2017-04-25), so "registered since" read from it is wrong. */
export const REGISTRATION_DATE_NOTE = "From SAM.gov's monthly public file, where this is the date of the latest registration submission, not necessarily the first registration. Check SAM.gov for when this entity first registered.";
const fromEntityApi = (raw: Row) => raw?.source === "entity_api";
const stringField = (description: string, maxLength = 200) => ({type: "string", maxLength, description});
export const ENTITY_TOOL = {
  name: "search_entities",
  description: "Answer SAM registration and socioeconomic questions: women-owned/WOSB/EDWOSB, veteran-owned/SDVOSB, HUBZone, 8(a), and small business. Search SAM.gov's monthly public file, with registrations SAM.gov changed since updated daily, by UEI, CAGE, name, NAICS and state; filters combine. any_naics includes secondary codes. Search defaults Active; UEI/CAGE includes inactive. Use the labeled business or SBA code filters below. For NAICS-specific small-business status, request assertions or All and check sbaSmallBusiness; 2X means for-profit, not small. Codes and active registration do not prove current SBA certification; check certificationExitDate and confirm SBA/SAM.gov status. Public-display opt-outs are excluded. To check a list of companies, pass ueis (up to 50) or legal_business_names (up to 10) in one call instead of one call per company. Up to 50 records/page.",
  inputSchema: {
    type: "object", properties: {
      uei: {type: "string", pattern: "^[A-Za-z0-9]{12}$", description: "Exact 12-character UEI."},
      ueis: {type: "array", items: {type: "string", pattern: "^[A-Za-z0-9]{12}$"}, minItems: 1, maxItems: MAX_BATCH_UEIS, description: `Several exact UEIs in one call (up to ${MAX_BATCH_UEIS}); each is looked up separately, inactive included, and answered in order under lookups. Use instead of uei.`},
      cage_code: {type: "string", pattern: "^[A-Za-z0-9]{5}$", description: "Exact 5-character CAGE code."},
      legal_business_name: stringField("Partial legal or DBA name; punctuation, spacing, ampersands and common company suffixes are normalized. Zero results include separately labeled possible name matches; names alone do not confirm identity."),
      legal_business_names: {type: "array", items: {type: "string", maxLength: 200}, minItems: 1, maxItems: MAX_BATCH_NAMES, description: `Several company names in one call (up to ${MAX_BATCH_NAMES}); each is searched like legal_business_name and answered in order under lookups, with the other filters applied to every name. Use instead of legal_business_name.`},
      primary_naics: {anyOf: [{type: "string", pattern: "^[0-9]{2,6}$"}, {type: "integer"}], description: "Designated primary NAICS, 2-6 digits."},
      any_naics: {anyOf: [{type: "string", pattern: "^[0-9]{2,6}$"}, {type: "integer"}], description: "Any listed NAICS, 2-6 digits."},
      state_code: {type: "string", pattern: "^[A-Za-z]{2}$", description: "Physical address state, 2-letter USPS code."},
      business_type_code: stringField("SAM business-type codes; ownership is generally self-selected, not SBA certification. Common codes: " + COMMON_BUSINESS_CODES.map(code => `${code}=${BUSINESS[code]}`).join("; ") + ". Other official 2-character business codes are accepted.", 2),
      sba_business_type_code: {type: "string", enum: Object.keys(SBA), description: "SBA source codes: " + Object.entries(SBA).map(([code, label]) => `${code}=${label}`).join("; ") + ". A4 is retired. These are monthly source codes, not proof of current certification; check certificationExitDate and confirm with SBA."},
      registration_status: {type: "string", enum: ["A", "E"], description: "A=Active (search default), E=expired (displayed as Inactive)."},
      purpose_of_registration: {type: "string", enum: ["Z1", "Z2", "Z3", "Z4", "Z5"]},
      include_sections: {type: "array", items: {type: "string", enum: ["entityRegistration", "coreData", "assertions", "All"]}, description: "Public sections only. Defaults to entityRegistration + coreData; entityRegistration is always included."},
      page: {type: "integer", minimum: 0, maximum: 1000, default: 0},
      size: {type: "integer", minimum: 1, maximum: 50, default: 10},
    }, additionalProperties: false,
  },
  annotations: {title: "Search Entities", readOnlyHint: true, destructiveHint: false, openWorldHint: false},
};

function text(args: Args, key: string, max = 200): string | undefined {
  const value = args[key];
  if (value === undefined || value === null) return undefined;
  if (typeof value !== "string") throw new ToolError(`${key} must be a string.`);
  if (value.length > max) throw new ToolError(`${key} exceeds maximum length of ${max} chars. Got ${value.length}.`);
  if (/[\x00-\x1f\x7f]/.test(value)) throw new ToolError(`${key} contains control characters. Remove the offending character and retry.`);
  return value.trim() || undefined;
}
function integer(args: Args, key: string, fallback: number, min: number, max: number): number {
  const n = args[key] ?? fallback;
  if (typeof n !== "number" || !Number.isInteger(n) || n < min || n > max) throw new ToolError(`${key} must be a whole number from ${min} to ${max}. Paginate instead.`);
  return n;
}
function naics(args: Args, key: string): string | undefined {
  const value = args[key];
  if (value === undefined || value === null || value === "") return undefined;
  const result = typeof value === "number" && Number.isInteger(value) ? String(value) : text(args, key, 6);
  if (!result || !/^\d{2,6}$/.test(result)) throw new ToolError(`${key}=${JSON.stringify(value)} must be a 2-6 digit NAICS code (no operators).`);
  return result;
}
function codes(row: Row, key: string): string[] {
  const value = row[key];
  if (!value) return [];
  const parsed = typeof value === "string" ? JSON.parse(value) : value;
  if (!Array.isArray(parsed) || parsed.some(v => typeof v !== "string")) throw new ToolError("The public entity extract contains invalid code data.");
  return parsed;
}
/** True when a registration the monthly file lists as Active has reached its expiration date since then.
 *  SAM.gov marks a registration Inactive once it expires (December 2026: PRODAR, INC. expired 2026-12-10,
 *  Inactive on SAM.gov, still served here as "Active" from the 2026-12-06 file). The expiration date itself
 *  counts: at 03:30 Eastern on 2026-12-21, all five sampled registrations expiring that day were already
 *  Inactive on SAM.gov (lastUpdateDate 2026-12-21). Dates are compared in US Eastern time, SAM.gov's own. */
export function registrationExpiredSinceFile(status: unknown, expiration: unknown, now: Date): boolean {
  if (status !== "Active" && status !== "A") return false;
  if (typeof expiration !== "string" || !/^\d{4}-\d{2}-\d{2}/.test(expiration)) return false;
  return expiration.slice(0, 10) <= easternDate(now);
}

function entity(row: Row, sections: Set<string>, now: Date, fileDate?: string | null, updatesThrough?: string | null): Row {
  const raw = row.record_json ? (typeof row.record_json === "string" ? JSON.parse(row.record_json) : row.record_json) : {};
  const value: Row = {
    entityRegistration: raw.entityRegistration ?? {
      ueiSAM: row.uei, cageCode: row.cage_code, legalBusinessName: row.legal_business_name,
      dbaName: row.dba_name, registrationStatus: row.registration_status === "A" ? "Active" : row.registration_status === "E" ? "Inactive" : row.registration_status,
      purposeOfRegistrationCode: row.purpose_of_registration, registrationDate: row.registration_date,
      activationDate: row.activation_date, registrationExpirationDate: row.expiration_date,
      lastUpdateDate: row.last_update_date, ueiStatus: row.uei_status,
      exclusionStatusFlag: row.exclusion_status_flag, publicDisplayFlag: row.public_display_flag,
    },
  };
  const registration = value.entityRegistration;
  const expiration = registration?.registrationExpirationDate ?? row.expiration_date;
  if (registration && registrationExpiredSinceFile(registration.registrationStatus ?? row.registration_status, expiration, now)) {
    registration.registrationStatus = "Inactive";
    registration.registrationStatusNote = updatesThrough
      ? `Listed as Active here (updated through ${updatesThrough}), but this registration expired on ${String(expiration).slice(0, 10)}; SAM.gov marks a registration Inactive once it expires. A renewal shows here after the next daily update; confirm current status on SAM.gov.`
      : `Listed as Active in the ${fileDate ?? "monthly"} file, but this registration expired on ${String(expiration).slice(0, 10)}; SAM.gov marks a registration Inactive once it expires. A renewal after the file date appears only in the next monthly file; confirm current status on SAM.gov.`;
  }
  if (registration && !fromEntityApi(raw) && registration.registrationDate) registration.registrationDateNote = REGISTRATION_DATE_NOTE;
  if (sections.has("coreData")) value.coreData = raw.coreData ?? {
    physicalAddress: {addressLine1: row.address_line_1, addressLine2: row.address_line_2, city: row.city, stateOrProvinceCode: row.state, zipCode: row.zip_code, countryCode: row.country},
    businessTypes: {
      businessTypeList: codes(row, "business_type_codes_json").map(code => ({businessTypeCode: code, ...(BUSINESS[code] ? {businessTypeDesc: BUSINESS[code]} : {})})),
      sbaBusinessTypeList: codes(row, "sba_business_type_codes_json").map(code => ({sbaBusinessTypeCode: code, ...(SBA[code] ? {sbaBusinessTypeDesc: SBA[code]} : {})})),
    },
  };
  if (sections.has("assertions")) value.assertions = raw.assertions ?? {
    goodsAndServices: {primaryNaics: row.primary_naics, naicsList: codes(row, "naics_codes_json").map(code => ({naicsCode: code, isPrimary: code === row.primary_naics ? "Y" : "N"}))},
  };
  const certifications = raw.coreData?.businessTypes?.sbaBusinessTypeList ?? value.coreData?.businessTypes?.sbaBusinessTypeList ?? [];
  const statuses = certifications.map((item: Row) => ({...item, lapsed: certificationLapsed(item.certificationExitDate, now)}));
  if (value.coreData?.businessTypes) value.coreData.businessTypes.sbaBusinessTypeList = statuses;
  // Status remains visible when callers request sections without coreData.
  if (statuses.length) value.sbaCertificationStatus = statuses.map((item: Row) => ({sbaBusinessTypeCode: item.sbaBusinessTypeCode, certificationExitDate: item.certificationExitDate ?? null, lapsed: item.lapsed}));
  // Older public imports used an extract-specific alias for the API field.
  // record_json is freshly parsed above; normalize only that key, preserving flags.
  const lastUpdate = String(registration?.lastUpdateDate ?? row.last_update_date ?? "").slice(0, 10);
  // The gap is in the monthly file only; SAM.gov's API record lists the certifications.
  if (!fromEntityApi(raw) && lastUpdate >= SBA_FILE_GAP.from && lastUpdate <= SBA_FILE_GAP.to) value.sbaCertificationNote = SBA_GAP_RECORD_NOTE;
  const naicsList = value.assertions?.goodsAndServices?.naicsList;
  if (Array.isArray(naicsList)) for (const entry of naicsList) {
    if (entry && typeof entry === "object" && Object.hasOwn(entry, "naicsSmallBusinessIndicator")) {
      if (!Object.hasOwn(entry, "sbaSmallBusiness") && ["Y", "N"].includes(entry.naicsSmallBusinessIndicator)) {
        entry.sbaSmallBusiness = entry.naicsSmallBusinessIndicator;
      }
      delete entry.naicsSmallBusinessIndicator;
    }
    // Loaded before the exception string was read: the extract's E (the code has size-standard exceptions)
    // was stored as small. E alone does not mean small (December 2026: Booz Allen's 541330, 541519 and
    // 541715 were served "Y"; SAM.gov says N under every standard), so the flag is unknown until reloaded.
    if (entry && typeof entry === "object" && entry.naicsException === "Y" && !Object.hasOwn(entry, "sizeStandardExceptions")) {
      delete entry.sbaSmallBusiness;
      entry.sbaSmallBusinessNote = LEGACY_EXCEPTION_NOTE;
    }
  }
  return value;
}

/** SAM.gov's monthly public file leaves out SBA certifications for most registrations last updated March 18-30,
 *  2026, though SAM.gov's entity API shows them. December 2026 file vs SAM.gov, WOSB (A9) last updated on a day:
 *  03-18 1 vs 70, 03-19 1 vs 84, 03-23 1 vs 57, 03-26 0 vs 44; 03-17 and 03-31 match. EDWOSB, HUBZone and 8(a)
 *  likewise (03-18..20: A0 2 vs 55, XX 5 vs 51, A6 3 vs 29). The stored rows hash-match what the file said, so
 *  the gap is in the file; about 500 certified firms nationally. Recheck when a new monthly file loads. */
export const SBA_FILE_GAP = {from: "2026-03-18", to: "2026-03-30"};
export const SBA_GAP_RECORD_NOTE = "SAM.gov's monthly public file leaves out SBA certifications (8(a), HUBZone, WOSB, EDWOSB) for most registrations last updated March 18-30, 2026, as this one was, though SAM.gov shows them. This entity may hold SBA certifications that are not listed here; check SAM.gov or SBA's certification search.";
export const SBA_GAP_FILTER_NOTE = "SBA-code searches can miss certified firms SAM.gov shows: the monthly public file leaves out SBA certifications for most registrations last updated March 18-30, 2026 (about 500 firms). Counts here run lower than SAM.gov's; check SAM.gov before treating a missing firm as not certified.";

export const LEGACY_EXCEPTION_NOTE = "This NAICS code has size-standard exceptions, and the data here does not say which standards the entity is small under, so small-business status for this code is not given here. Check the entity's NAICS size-standard answers on SAM.gov.";

/** A registration whose exclusionStatusFlag says N while SAM.gov's daily exclusions list has an active exclusion
 *  for its UEI (December 2026: EV5EP3N9F4X9, excluded 2026-12-18; SAM.gov's own entity record also still said N).
 *  Read in the search's own query (ACTIVE_EXCLUSION_SQL); the flag stays as SAM.gov's entity record gives it. */
const ACTIVE_EXCLUSION_SQL = "(SELECT min(x.activation_date) FROM exclusions x WHERE x.uei = selected.uei AND x.record_status = 'Active' COLLATE NOCASE)";
function exclusionNote(registration: Row | undefined, since: unknown): boolean {
  if (!registration || registration.exclusionStatusFlag === "Y" || typeof since !== "string") return false;
  registration.exclusionStatusNote = `SAM.gov's daily exclusions list has an active exclusion for this UEI${since ? ` (active since ${since.slice(0, 10)})` : ""}, though this registration's exclusionStatusFlag says N. Check search_exclusions and SAM.gov before relying on the flag.`;
  return true;
}

export function certificationLapsed(exit: unknown, now: Date): boolean | null {
  if (typeof exit !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(exit.slice(0, 10))) return null;
  const date = exit.slice(0, 10), parsed = Date.parse(date + "T00:00:00Z");
  if (!Number.isFinite(parsed) || new Date(parsed).toISOString().slice(0, 10) !== date) return null;
  // US Eastern, SAM.gov's own clock, as registrationExpiredSinceFile uses.
  return date < easternDate(now);
}
// Counting every match of a broad search (a common word, a whole state) took
// seconds; past this many the total says "more than" and stops counting. Pages
// are unchanged: each is still read from all matches in the same order.
export const TOTAL_RECORDS_CAP = 1000;
const KEY_COLUMNS = "e.legal_business_name AS key_name, e.uei AS key_uei, e.entity_id AS key_id";
function totals(count: number) {
  if (count <= TOTAL_RECORDS_CAP) return {totalRecords: count};
  return {totalRecords: TOTAL_RECORDS_CAP, totalRecordsCapped: true, totalRecordsNote: TOTAL_RECORDS_NOTE};
}
export const TOTAL_RECORDS_NOTE = "More than 1,000 registrations match, so the count stops at 1,000. Every match is still searchable: results come in the same order, and later pages continue past 1,000. To narrow it, add a state, a NAICS code or more of the company name.";

const TOTAL_RECORDS_CAPPED_NOTE = "totalRecords stops at 1,000: more registrations may match, and pages past 1,000 still return them. Narrow the filters for an exact count.";

/** present: the registration is in the copy anyway (SAM.gov's API has since supplied a record the monthly file
 *  garbled), so it needs no "not in this copy" note. */
const QUARANTINE_SQL = "SELECT q.uei, q.cage_code, q.legal_business_name, q.reason, EXISTS(SELECT 1 FROM entities e WHERE e.uei = q.uei) AS present FROM entity_quarantine q ORDER BY q.uei";
/** Said when the list of skipped records could not be read: the answer may lack a note it should have. Such an
 *  answer is marked incomplete and is not cached. */
export const QUARANTINE_UNREAD_NOTE = "The list of SAM.gov records left out (or kept at an older version) could not be read just now, so this answer may be incomplete: a registration missing or out of date here may have no note saying so. Check SAM.gov, or try again shortly.";

/** Warn only the searches that match a company whose source record was skipped: a garbled row in SAM.gov's monthly
 *  file (not in this copy), or a daily SAM.gov API update that could not be read (reason entity_api_...; the copy
 *  keeps the older version of that registration). */
function quarantineNotes(rows: Row[], query: {uei?: string, cage?: string, name?: string}, fileDate: string | undefined): string[] {
  const name = query.name ? normalizedName(query.name) : "";
  const hits = rows.filter(row => !(Number(row.present) && !String(row.reason ?? "").startsWith("entity_api_")) && (
    (query.uei && row.uei === query.uei) || (query.cage && row.cage_code === query.cage) ||
    (name && normalizedName(row.legal_business_name).includes(name))));
  const unique = [...new Map(hits.map(row => [row.uei, row])).values()].slice(0, 5);
  return unique.map(row => String(row.reason ?? "").startsWith("entity_api_")
    ? `A newer SAM.gov update for ${row.legal_business_name} (UEI ${row.uei}) couldn't be read; this shows the last good version. Check SAM.gov for this registration.`
    : `SAM.gov's ${fileDate ?? "current"} public file had a malformed record for ${row.legal_business_name} (UEI ${row.uei}), so it is not included here. Check SAM.gov for this registration.`);
}

/** Whether a failed batch failed on reading the skipped-records list (its table refused or missing), not on the
 *  search itself, time, load or the network: only then is the search worth running alone. */
function quarantineRefused(error: unknown): boolean {
  const reason = error instanceof EntityOriginError ? (error.status === 400 ? error.detail ?? "" : "")
    : error instanceof Error ? error.message : String(error);
  return /entity_quarantine/.test(reason);
}

const ENTITY_BATCHES: BatchSpec[] = [
  {listKey: "ueis", singleKey: "uei", max: MAX_BATCH_UEIS, what: "UEI"},
  {listKey: "legal_business_names", singleKey: "legal_business_name", max: MAX_BATCH_NAMES, what: "name"},
];
export async function searchEntities(db: Database, args: Args, now = new Date(), nameIndexDb?: Database): Promise<Row> {
  const batch = batchRequest(args, ENTITY_BATCHES);
  if (batch) return runBatch(args, batch, (one): Promise<Row> => searchEntities(db, one, now, nameIndexDb));
  const result = await searchEntitiesOnce(db, args, now, nameIndexDb);
  const error = unknownStateCodeError("state_code", args.state_code, Number((result as {totalRecords?: number}).totalRecords ?? -1), "registration matching these filters");
  if (error) throw error;
  return result;
}
async function searchEntitiesOnce(db: Database, args: Args, now: Date, nameIndexDb?: Database) {
  if (!db || typeof db.prepare !== "function") throw new ToolError("SAM.gov public entity data is unavailable; confirm registration status on SAM.gov.");
  const allowed = Object.keys(ENTITY_TOOL.inputSchema.properties);
  const extra = Object.keys(args).filter(k => !allowed.includes(k));
  if (extra.length) throw new ToolError(`Unknown argument${extra.length > 1 ? "s" : ""}: ${extra.join(", ")}. Allowed: ${allowed.join(", ")}.`);
  const page = integer(args, "page", 0, 0, 1000), size = integer(args, "size", 10, 1, 50);
  const where: string[] = [], params: unknown[] = [];
  const exact = (column: string, value: string | undefined) => {if (value !== undefined) {where.push(`${column} = ?`); params.push(value);}};
  const uei = text(args, "uei", 12)?.toUpperCase(), cage = text(args, "cage_code", 5)?.toUpperCase();
  if (uei && !/^[A-Z0-9]{12}$/.test(uei)) throw new ToolError(`uei must be 12 uppercase alphanumeric characters. Got ${JSON.stringify(args.uei)}.`);
  if (cage && !/^[A-Z0-9]{5}$/.test(cage)) throw new ToolError(`cage_code must be 5 uppercase alphanumeric characters. Got ${JSON.stringify(args.cage_code)}.`);
  if (args.uei !== undefined && !uei) throw new ToolError("uei cannot be empty.");
  if (args.cage_code !== undefined && !cage) throw new ToolError("cage_code cannot be empty.");
  exact("e.uei", uei); exact("e.cage_code", cage);
  const name = text(args, "legal_business_name");
  const nameFilter = name ? namePredicate(["e.legal_business_name", "e.dba_name"], name) : undefined;
  const primaryNaics = naics(args, "primary_naics");
  if (primaryNaics) {
    if (primaryNaics.length >= 6) {
      exact("e.primary_naics", primaryNaics);
    } else {
      const upper = primaryNaics.slice(0, -1) + String.fromCharCode(primaryNaics.charCodeAt(primaryNaics.length - 1) + 1);
      where.push("(e.primary_naics >= ? AND e.primary_naics < ?)");
      params.push(primaryNaics, upper);
    }
  }
  const anyNaics = naics(args, "any_naics");
  const state = text(args, "state_code", 2)?.toUpperCase();
  if (state && !/^[A-Z]{2}$/.test(state)) throw new ToolError(`state_code must be 2-letter USPS (e.g. 'VA', 'CA'). Got ${JSON.stringify(args.state_code)}.`);
  exact("e.state", state);
  const business = text(args, "business_type_code", 2)?.toUpperCase(), sba = text(args, "sba_business_type_code", 2)?.toUpperCase();
  if (business && Object.hasOwn(SBA, business)) throw new ToolError(`business_type_code=${JSON.stringify(args.business_type_code)} is an SBA certification code (${SBA[business]}). SAM.gov filters SBA certifications through a separate parameter; pass it as sba_business_type_code instead.`);
  if (business && !/^[A-Z0-9]{2}$/.test(business)) throw new ToolError("business_type_code must be a 2-character code from the SAM Functional Data Dictionary (e.g. QF, A2, 8W, NB, A3).");
  if (sba && !Object.hasOwn(SBA, sba)) throw new ToolError(`sba_business_type_code must be one of: ${Object.keys(SBA).join(", ")}.`);
  const status = text(args, "registration_status", 1)?.toUpperCase() ?? (uei || cage ? undefined : "A");
  if (status && status !== "A" && status !== "E") throw new ToolError("registration_status must be A (Active) or E (expired, displayed as Inactive).");
  const purpose = text(args, "purpose_of_registration", 2)?.toUpperCase();
  if (purpose && !/^Z[1-5]$/.test(purpose)) throw new ToolError("purpose_of_registration must be one of: Z1, Z2, Z3, Z4, Z5.");
  exact("e.purpose_of_registration", purpose);
  // Unary '+' suppresses the low-selectivity entities_status_name index when a
  // selective indexed filter is present without a covering sort-order index
  // (state-only uses entities_state_status_name, purpose-only uses
  // entities_purpose_status, state + purpose uses either covering index in sort
  // order, and state + exact 6-digit primary_naics uses entities_state_naics).
  const coveredByComposite = Boolean(
    !uei && !cage && !sba && !anyNaics && !business && !name && (
      (state && !primaryNaics) ||
      (purpose && !state && !primaryNaics) ||
      (state && primaryNaics && primaryNaics.length >= 6 && !purpose)
    ),
  );
  let selectiveFilter = Boolean(
    !coveredByComposite && (
      uei || cage || sba ||
      (primaryNaics && (primaryNaics.length >= 4 || state || anyNaics))
    ),
  );
  // For potentially-sparse filters without a guaranteed small driver
  // (business_type_code like A3 with or without state/purpose, any_naics of any
  // length including common 6-digit codes like 541511, or 2-3 digit primary_naics),
  // run a tiny index-only count cap so 0-row/small sets drive from the filter
  // index while huge sets stay on EXISTS + covering sort-order indexes.
  const canUseSbaCerts = Boolean(sba && !uei && !cage && !name && !business && !primaryNaics && !anyNaics && !purpose);
  const canUseNaicsSorted = Boolean(anyNaics && anyNaics.length >= 6 && !uei && !cage && !name && !sba && !business && !primaryNaics && !purpose);
  const requested = args.include_sections ?? ["entityRegistration", "coreData"];
  if (!Array.isArray(requested) || requested.some(s => typeof s !== "string" || !["entityRegistration", "coreData", "assertions", "All"].includes(s))) throw new ToolError("include_sections supports only public entityRegistration, coreData, assertions, or All.");
  const sections = new Set<string>(requested.includes("All") ? ["entityRegistration", "coreData", "assertions"] : requested as string[]);
  const columns = ["entity_id", "uei", "cage_code", "legal_business_name", "dba_name", "registration_status",
    "purpose_of_registration", "registration_date", "activation_date", "expiration_date", "last_update_date",
    "uei_status", "exclusion_status_flag", "public_display_flag", "address_line_1", "address_line_2",
    "city", "state", "zip_code", "country", "primary_naics", "entity_structure", "entity_url",
    "naics_codes_json", "business_type_codes_json", "sba_business_type_codes_json", "record_json"];
  const projection = [...columns.map(column => `'${column}', ${column}`), `'active_exclusion_since', ${ACTIVE_EXCLUSION_SQL}`].join(", ");
  let snapshot: Row | undefined;
  if (canUseSbaCerts) {
    try {
      const today = now.toISOString().slice(0, 10);
      const w = ["code = ?"];
      const p: unknown[] = [today, sba];
      if (status) {w.push("registration_status = ?"); p.push(status === "A" ? "Active" : "Inactive");}
      if (state) {w.push("state = ?"); p.push(state);}
      w.push("NOT EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='entities' AND state='applying')");
      const sql = `WITH sba_hits AS NOT MATERIALIZED (
          SELECT entity_id,
            CASE WHEN exit_date = '' THEN 1 WHEN exit_date >= ? THEN 0 ELSE 2 END AS sba_rank,
            legal_business_name, uei
          FROM entity_sba_certs WHERE ${w.join(" AND ")}
        ),
        selected AS (
          SELECT e.* FROM (
            SELECT entity_id, sba_rank, legal_business_name, uei FROM sba_hits
            ORDER BY sba_rank, legal_business_name COLLATE NOCASE, uei, entity_id
            LIMIT ? OFFSET ?
          ) k
          JOIN entities e ON e.entity_id = k.entity_id
          ORDER BY k.sba_rank, e.legal_business_name COLLATE NOCASE, e.uei, e.entity_id
        )
        SELECT (SELECT COUNT(*) FROM (SELECT 1 FROM sba_hits LIMIT ${TOTAL_RECORDS_CAP + 1})) AS total_records,
          (SELECT json_group_array(json_object(${projection})) FROM selected) AS records,
          EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='entities' AND state='applying') AS refreshing,
          EXISTS(SELECT 1 FROM entity_sba_certs LIMIT 1) AS covering_populated,
          s.* FROM extract_status s WHERE s.kind = 'entities'`;
      const covered = (await db.prepare(sql).bind(...p, size, page * size).all<Row>()).results[0];
      if (covered?.covering_populated) snapshot = covered;
    } catch { /* fall back to entities + entity_business_types if side table absent */ }
  } else if (canUseNaicsSorted) {
    try {
      const w = ["code = ?"];
      const p: unknown[] = [anyNaics];
      if (status) {w.push("registration_status = ?"); p.push(status === "A" ? "Active" : "Inactive");}
      if (state) {w.push("state = ?"); p.push(state);}
      w.push("NOT EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='entities' AND state='applying')");
      const sql = `WITH naics_hits AS NOT MATERIALIZED (
          SELECT entity_id, legal_business_name, uei
          FROM entity_naics_sorted WHERE ${w.join(" AND ")}
        ),
        selected AS (
          SELECT e.* FROM (
            SELECT entity_id FROM naics_hits
            ORDER BY legal_business_name COLLATE NOCASE, uei, entity_id
            LIMIT ? OFFSET ?
          ) k
          JOIN entities e ON e.entity_id = k.entity_id
          ORDER BY e.legal_business_name COLLATE NOCASE, e.uei, e.entity_id
        )
        SELECT (SELECT COUNT(*) FROM (SELECT 1 FROM naics_hits LIMIT ${TOTAL_RECORDS_CAP + 1})) AS total_records,
          (SELECT json_group_array(json_object(${projection})) FROM selected) AS records,
          EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='entities' AND state='applying') AS refreshing,
          EXISTS(SELECT 1 FROM entity_naics_sorted LIMIT 1) AS covering_populated,
          s.* FROM extract_status s WHERE s.kind = 'entities'`;
      const covered = (await db.prepare(sql).bind(...p, size, page * size).all<Row>()).results[0];
      if (covered?.covering_populated) snapshot = covered;
    } catch { /* fall back to entities + entity_naics if side table absent */ }
  }
  let probeSelectiveBusiness = false;
  let probeSelectiveAnyNaics = false;
  if (!snapshot && !selectiveFilter && !coveredByComposite && !name) {
    const countCap = async (sql: string, bind: unknown[]) => {
      try {
        const row = (await db.prepare(sql).bind(...bind).all<{n: number}>()).results[0];
        return Number(row?.n ?? Infinity);
      } catch {
        return Infinity;
      }
    };
    if (business && !uei && !cage && !sba) {
      if (await countCap("SELECT COUNT(*) AS n FROM (SELECT 1 FROM entity_business_types WHERE kind = 'business' AND code = ? LIMIT 15001)", [business]) <= 15000) {
        selectiveFilter = true;
        probeSelectiveBusiness = true;
      }
    }
    if (!selectiveFilter && anyNaics && !uei && !cage && !sba && !primaryNaics) {
      const anyCount = anyNaics.length >= 6
        ? await countCap("SELECT COUNT(*) AS n FROM (SELECT 1 FROM entity_naics WHERE code = ? LIMIT 15001)", [anyNaics])
        : await countCap(
            "SELECT COUNT(*) AS n FROM (SELECT 1 FROM entity_naics WHERE code >= ? AND code < ? LIMIT 15001)",
            [anyNaics, anyNaics.slice(0, -1) + String.fromCharCode(anyNaics.charCodeAt(anyNaics.length - 1) + 1)],
          );
      if (anyCount <= 15000) {
        selectiveFilter = true;
        probeSelectiveAnyNaics = true;
      }
    }
    if (!selectiveFilter && primaryNaics && primaryNaics.length < 4 && !state && !anyNaics) {
      const upper = primaryNaics.slice(0, -1) + String.fromCharCode(primaryNaics.charCodeAt(primaryNaics.length - 1) + 1);
      if (await countCap("SELECT COUNT(*) AS n FROM (SELECT 1 FROM entities WHERE primary_naics >= ? AND primary_naics < ? LIMIT 15001)", [primaryNaics, upper]) <= 15000) {
        selectiveFilter = true;
      }
    }
  }
  // Build dynamic WHERE clauses per run so any_naics and sba only switch to
  // correlated EXISTS for name searches when the trigram name index actually
  // supplied candidates (when name falls back to unindexed, sba must stay IN so
  // SQLite drives from the small SBA index instead of scanning all 900k entities).
  // Also probe any_naics via EXISTS whenever it is high-cardinality or another
  // driver (uei, cage, primaryNaics, sba, selective business, or state) owns the scan.
  const buildFilters = (hasIndexedName: boolean) => {
    const w = [...where], p = [...params];
    const anyNaicsUseExists = Boolean(
      uei || cage || primaryNaics || sba || hasIndexedName || probeSelectiveBusiness || !probeSelectiveAnyNaics,
    );
    if (anyNaics) {
      if (anyNaics.length >= 6) {
        w.push(anyNaicsUseExists
          ? "EXISTS (SELECT 1 FROM entity_naics en WHERE en.entity_id = e.entity_id AND en.code = ?)"
          : "e.entity_id IN (SELECT entity_id FROM entity_naics WHERE code = ?)");
        p.push(anyNaics);
      } else {
        const upper = anyNaics.slice(0, -1) + String.fromCharCode(anyNaics.charCodeAt(anyNaics.length - 1) + 1);
        w.push(anyNaicsUseExists
          ? "EXISTS (SELECT 1 FROM entity_naics en WHERE en.entity_id = e.entity_id AND en.code >= ? AND en.code < ?)"
          : "e.entity_id IN (SELECT entity_id FROM entity_naics WHERE code >= ? AND code < ?)");
        p.push(anyNaics, upper);
      }
    }
    if (business) {
      w.push(probeSelectiveBusiness
        ? "e.entity_id IN (SELECT entity_id FROM entity_business_types WHERE kind = ? AND code = ?)"
        : "EXISTS (SELECT 1 FROM entity_business_types bt WHERE bt.entity_id = e.entity_id AND bt.kind = ? AND bt.code = ?)");
      p.push("business", business);
    }
    if (sba) {
      const sbaUseExists = Boolean(uei || cage || hasIndexedName);
      w.push(sbaUseExists
        ? "EXISTS (SELECT 1 FROM entity_business_types bt WHERE bt.entity_id = e.entity_id AND bt.kind = ? AND bt.code = ?)"
        : "e.entity_id IN (SELECT entity_id FROM entity_business_types WHERE kind = ? AND code = ?)");
      p.push("sba", sba);
    }
    const suppressStatusIndex = Boolean(
      selectiveFilter && !(state && anyNaics && anyNaicsUseExists && !uei && !cage && !sba && !primaryNaics && !probeSelectiveBusiness),
    );
    if (status) {w.push(suppressStatusIndex ? "+e.registration_status = ?" : "e.registration_status = ?"); p.push(status === "A" ? "Active" : "Inactive");}
    return {w, p};
  };
  // The skipped-records list matters only to a search by UEI, CAGE or name. Where the database runs batches, it is
  // read in the same request (and snapshot) as the search; otherwise after it, only when the file skipped records.
  const wantsQuarantine = Boolean(uei || cage || name);
  const quarantineStatement = wantsQuarantine && typeof db.batch === "function" ? db.prepare(QUARANTINE_SQL).bind() : undefined;
  let quarantineRows: Row[] | undefined;
  let quarantineUnread = false;
  const read = async (statement: Statement): Promise<Row | undefined> => {
    if (!quarantineStatement) return (await statement.all<Row>()).results[0];
    try {
      const [main, quarantine] = await db.batch!([statement, quarantineStatement]);
      quarantineRows = quarantine.results;
      quarantineUnread = false;
      return main.results[0];
    } catch (error) {
      if (!quarantineRefused(error)) throw error;
      // The search alone: if it is refused too, its own error stands.
      const row = (await statement.all<Row>()).results[0];
      quarantineRows = undefined;
      quarantineUnread = true;
      return row;
    }
  };
  if (!snapshot) {
    // The origin's copy holds its own name index: the index lookup runs inside the search query (one request).
    const folded = name && nameIndexDb && nameIndexDb === db ? foldedNameIndex("entities", [name]) : undefined;
    const candidates = name && !folded ? await nameIndexCandidates(nameIndexDb, "entities", name) : undefined;
    const runQuery = async (indexed: NameIndexCandidates | FoldedNameIndex | undefined) => {
    const fold = indexed && "cte" in indexed ? indexed : undefined;
    const {w: baseWhere, p: baseParams} = buildFilters(Boolean(indexed));
    const fullWhere = nameFilter ? [...baseWhere, nameFilter.sql] : baseWhere;
    const fullParams = nameFilter ? [...baseParams, ...nameFilter.values] : baseParams;
    const clause = " WHERE " + [...fullWhere, "NOT EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='entities' AND state='applying')"].join(" AND ");
    let queryParams = fullParams;
    let matching = `matches AS NOT MATERIALIZED (SELECT e.rowid AS matched_rowid, e.* FROM entities e${clause})`;
    if (name) {
      // D1 has no ANALYZE statistics, so a plain rowid IN filter lets SQLite
      // walk every active registration. CROSS JOIN fixes the order: candidates first.
      const stable = "NOT EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='entities' AND state='applying')";
      const compact = normalizedName(name);
      const legalPre = fastGlobPredicate("e.legal_business_name", name);
      const dbaPre = fastGlobPredicate("e.dba_name", name);
      // Fast-path: when a pure ASCII alphanumeric query already appears verbatim
      // in lower(col) and the column is >35 chars longer than compact, it is
      // guaranteed a non-exact partial match — skipping the 7-stage compactSQL().
      const canFastPartial = /^[a-z0-9]+$/.test(compact);
      const fastLen = compact.length + 35;
      const normExpr = (col: string) => canFastPartial
        ? `CASE WHEN instr(lower(${col}), ?) > 0 AND length(${col}) > ${fastLen} THEN '_' || ? ELSE ${compactSQL(col, name)} END`
        : compactSQL(col, name);
      const normParams = canFastPartial ? [compact, compact] : [];
      const selectivePurpose = Boolean(purpose && purpose !== "Z2");
      const hasOtherIndexedFilter = Boolean(uei || cage || state || primaryNaics || (anyNaics && probeSelectiveAnyNaics) || sba || selectivePurpose || probeSelectiveBusiness);
      if (indexed || hasOtherIndexedFilter) {
        // Single pass over either trigram candidates or the selective filter's
        // index: binds candidate IDs once, skips the 178k nationwide DBA scan,
        // and evaluates compactSQL() at most once per GLOB survivor.
        const source = fold ? fold.source("entities", "e") : indexed ? "json_each(?) AS c CROSS JOIN entities e ON e.rowid = c.value" : "entities e";
        const narrowedParams = indexed && !fold ? [(indexed as NameIndexCandidates).ids] : [];
        const baseClause = [...baseWhere, stable].join(" AND ");
        matching = `cand AS (
          SELECT e.rowid AS matched_rowid, ${KEY_COLUMNS},
            CASE WHEN ${legalPre.sql} THEN ${normExpr("e.legal_business_name")} ELSE '' END AS legal_norm,
            CASE WHEN e.dba_name IS NOT NULL AND e.dba_name <> '' AND ${dbaPre.sql} THEN ${normExpr("e.dba_name")} ELSE '' END AS dba_norm
          FROM ${source} WHERE ${baseClause}),
          matched_keys AS MATERIALIZED (
            SELECT matched_rowid,
              min(
                CASE WHEN instr(legal_norm, ?) > 0 THEN (CASE WHEN legal_norm = ? THEN 0 ELSE 3 END) ELSE 9 END,
                CASE WHEN instr(dba_norm, ?) > 0 THEN (CASE WHEN dba_norm = ? THEN 1 ELSE 2 END) ELSE 9 END
              ) AS name_rank,
              key_name, key_uei, key_id
            FROM cand
            WHERE instr(legal_norm, ?) > 0 OR instr(dba_norm, ?) > 0),
          matches AS NOT MATERIALIZED (SELECT e.rowid AS matched_rowid, e.*, k.name_rank FROM entities e JOIN matched_keys k ON e.rowid=k.matched_rowid)`;
        queryParams = [...legalPre.values, ...normParams, ...dbaPre.values, ...normParams, ...narrowedParams, ...baseParams, compact, compact, compact, compact, compact, compact];
      } else {
        // Unindexed broad/2-char name search with no selective filter: walk
        // entities_status_name (or entities_purpose_status) in sort order and
        // cap both legal and DBA arms at max(1001, (page+1)*size) so common
        // words ("solutions", "services", "GE") stop early instead of scanning
        // all 900k rows and tripping D1 overload protection.
        const scanCap = Math.max(TOTAL_RECORDS_CAP + 1, (page + 1) * size);
        const legalClause = [...baseWhere, legalPre.sql, stable].join(" AND ");
        const dbaClause = [...baseWhere, "e.dba_name IS NOT NULL", "e.dba_name <> ''", dbaPre.sql, stable].join(" AND ");
        // Fast 1ms prefix seek on entities_status_name so exact/prefix matches
        // ("Solutions", "Solutions LLC", "GE") are never missed when the broad
        // alphabetical substring scan hits scanCap earlier in the alphabet.
        const trimmedPrefix = name.trim().toLowerCase();
        const hasPrefixSeek = trimmedPrefix.length >= 2 && /^[a-z0-9]/.test(trimmedPrefix);
        const prefixUpper = hasPrefixSeek
          ? trimmedPrefix.slice(0, -1) + String.fromCharCode(trimmedPrefix.charCodeAt(trimmedPrefix.length - 1) + 1)
          : "";
        const prefixClause = [...baseWhere, "e.legal_business_name >= ? COLLATE NOCASE", "e.legal_business_name < ? COLLATE NOCASE", stable].join(" AND ");
        const prefixUnion = hasPrefixSeek
          ? `UNION ALL
          SELECT * FROM (
            SELECT matched_rowid, is_dba, norm, key_name, key_uei, key_id FROM (
              SELECT e.rowid AS matched_rowid, 0 AS is_dba, ${normExpr("e.legal_business_name")} AS norm, ${KEY_COLUMNS}
              FROM entities e WHERE ${prefixClause}
              ORDER BY e.legal_business_name COLLATE NOCASE, e.uei, e.entity_id
              LIMIT 50
            ) WHERE instr(norm, ?) > 0
          )`
          : "";
        const prefixParams = hasPrefixSeek ? [...normParams, ...baseParams, trimmedPrefix, prefixUpper, compact] : [];
        matching = `name_raw AS (
          SELECT * FROM (
            SELECT matched_rowid, is_dba, norm, key_name, key_uei, key_id FROM (
              SELECT e.rowid AS matched_rowid, 0 AS is_dba, ${normExpr("e.legal_business_name")} AS norm, ${KEY_COLUMNS}
              FROM entities e WHERE ${legalClause}
              ORDER BY e.legal_business_name COLLATE NOCASE, e.uei, e.entity_id
            ) WHERE instr(norm, ?) > 0 LIMIT ${scanCap}
          )
          ${prefixUnion}
          UNION ALL
          SELECT * FROM (
            SELECT matched_rowid, is_dba, norm, key_name, key_uei, key_id FROM (
              SELECT e.rowid AS matched_rowid, 1 AS is_dba, ${normExpr("e.dba_name")} AS norm, ${KEY_COLUMNS}
              FROM entities e INDEXED BY entities_dba_name WHERE ${dbaClause}
            ) WHERE instr(norm, ?) > 0 LIMIT ${scanCap}
          )),
          name_keys AS (
            SELECT matched_rowid,
              CASE WHEN is_dba = 0 THEN (CASE WHEN norm = ? THEN 0 ELSE 3 END) ELSE (CASE WHEN norm = ? THEN 1 ELSE 2 END) END AS name_rank,
              key_name, key_uei, key_id
            FROM name_raw),
          matched_keys AS MATERIALIZED (SELECT matched_rowid, min(name_rank) AS name_rank, key_name, key_uei, key_id FROM name_keys GROUP BY matched_rowid),
          matches AS NOT MATERIALIZED (SELECT e.rowid AS matched_rowid, e.*, k.name_rank FROM entities e JOIN matched_keys k ON e.rowid=k.matched_rowid)`;
        queryParams = [...normParams, ...baseParams, ...legalPre.values, compact, ...prefixParams, ...normParams, ...baseParams, ...dbaPre.values, compact, compact, compact];
      }
    }
    const order: string[] = [];
    const sortParams: unknown[] = [];
    let sbaRankExpr: string | undefined;
    if (sba) {
      const entries = "json_each(coalesce(json_extract(record_json, '$.coreData.businessTypes.sbaBusinessTypeList'), '[]'))";
      const code = "json_extract(value, '$.sbaBusinessTypeCode') = ?";
      const exit = "substr(json_extract(value, '$.certificationExitDate'), 1, 10)";
      const valid = `length(${exit})=10 AND ${exit} GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND date(${exit}, '+0 days')=${exit}`;
      const today = now.toISOString().slice(0, 10);
      // Fast-path: skip JSON parsing when record_json has no certificationExitDate;
      // otherwise single json_each scan producing 0=active, 2=lapsed, 1=unknown.
      sbaRankExpr = `CASE WHEN record_json IS NULL OR instr(record_json, 'certificationExitDate') = 0 THEN 1 ELSE COALESCE((SELECT CASE MAX(CASE WHEN ${valid} AND ${exit} >= ? THEN 2 WHEN ${valid} AND ${exit} < ? THEN 1 ELSE 0 END) WHEN 2 THEN 0 WHEN 1 THEN 2 ELSE 1 END FROM ${entries} WHERE ${code}), 1) END`;
      sortParams.push(today, today, sba);
    }
    if (name) order.push("name_rank");
    order.push("legal_business_name COLLATE NOCASE", "uei", "entity_id");
    // A name search without an SBA sort orders and counts its matches by the keys
    // the name scan already read, then reads full records for the one page only.
    // Filtered non-name searches and name+SBA likewise defer full-row reads
    // until after LIMIT/OFFSET so temp B-tree sorts never copy record_json.
    const byKeys = Boolean(name && !sba);
    const deferredNameSba = Boolean(name && sba);
    const deferredSba = !name && Boolean(sba);
    const deferredSort = !name && !sba && selectiveFilter;
    const selected = byKeys
      ? `selected AS (SELECT e.*, k.name_rank FROM (SELECT * FROM matched_keys ORDER BY name_rank, key_name COLLATE NOCASE, key_uei, key_id LIMIT ? OFFSET ?) k
          JOIN entities e ON e.rowid = k.matched_rowid ORDER BY ${order.join(", ")})`
      : deferredNameSba
        ? `selected AS (SELECT e.*, k.name_rank FROM (SELECT matched_rowid, ${sbaRankExpr} AS sba_rank, name_rank, legal_business_name, uei, entity_id FROM matches ORDER BY sba_rank, ${order.join(", ")} LIMIT ? OFFSET ?) k
            JOIN entities e ON e.rowid = k.matched_rowid ORDER BY k.sba_rank, k.name_rank, e.legal_business_name COLLATE NOCASE, e.uei, e.entity_id)`
        : deferredSba
          ? `selected AS (SELECT e.* FROM (SELECT matched_rowid, ${sbaRankExpr} AS sba_rank, legal_business_name, uei, entity_id FROM matches ORDER BY sba_rank, ${order.join(", ")} LIMIT ? OFFSET ?) k
              JOIN entities e ON e.rowid = k.matched_rowid ORDER BY k.sba_rank, e.legal_business_name COLLATE NOCASE, e.uei, e.entity_id)`
          : deferredSort
            ? `selected AS (SELECT e.* FROM (SELECT matched_rowid FROM matches ORDER BY ${order.join(", ")} LIMIT ? OFFSET ?) k
                JOIN entities e ON e.rowid = k.matched_rowid ORDER BY ${order.join(", ")})`
            : `selected AS (SELECT * FROM matches ORDER BY ${[...(sbaRankExpr ? [sbaRankExpr] : []), ...order].join(", ")} LIMIT ? OFFSET ?)`;
    return read(db.prepare(`WITH ${fold ? `${fold.cte},\n      ` : ""}${matching},
      ${selected}
      SELECT (SELECT COUNT(*) FROM (SELECT 1 FROM ${byKeys || deferredNameSba ? "matched_keys" : "matches"} LIMIT ${TOTAL_RECORDS_CAP + 1})) AS total_records,
      (SELECT json_group_array(json_object(${projection})) FROM selected) AS records,
      EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='entities' AND state='applying') AS refreshing,
      ${fold ? `${fold.columns}, ` : ""}s.* FROM extract_status s WHERE s.kind = 'entities'`).bind(...(fold ? fold.params : []), ...queryParams, ...sortParams, size, page * size));
  };
    if (folded) {
      snapshot = await runQuery(folded);
      // Used only when the index's candidates were complete and built from the snapshot read; otherwise without it.
      if (!foldedIndexUsable(folded, snapshot)) snapshot = await runQuery(undefined);
    } else {
      snapshot = await runQuery(candidates);
      // The index must describe the snapshot this search read; otherwise search without it.
      if (!nameIndexMatches(candidates, snapshot)) snapshot = await runQuery(undefined);
    }
  }
  if (snapshot?.refreshing) throw new ToolError("SAM.gov public entity data is refreshing. Try again in about 30 minutes; confirm current registration on SAM.gov.");
  const quarantined = Number(snapshot?.quarantined_rows ?? snapshot?.rejected_rows ?? 0);
  let skipped: string[] = [];
  let incomplete = false;
  if (quarantined > 0 && wantsQuarantine) {
    if (!quarantineRows && !quarantineUnread) {
      try {quarantineRows = (await db.prepare(QUARANTINE_SQL).bind().all<Row>()).results;}
      catch {quarantineUnread = true;}
    }
    if (quarantineRows) skipped = quarantineNotes(quarantineRows, {uei, cage, name}, snapshot?.file_date);
    else incomplete = true;
  }
  const updatesThrough: string | null = typeof snapshot?.updates_through === "string" ? snapshot.updates_through : null;
  const freshness = updatesThrough ? dataFreshness("entity_updates", updatesThrough, now) : dataFreshness("entities", snapshot?.file_date, now);
  const provenance = {
    ...freshness,
    source: updatesThrough
      ? snapshot?.api_backfill_at
        ? "SAM.gov Entity Management API (public records), updated daily, over the SAM.gov public Entity Registration monthly V2 extract"
        : "SAM.gov public Entity Registration monthly V2 extract, with registrations SAM.gov changed since updated daily from its Entity Management API (public records)"
      : "SAM.gov public Entity Registration monthly V2 extract",
    file_name: snapshot?.file_name ?? null, file_date: snapshot?.file_date ?? null,
    ...(updatesThrough ? {updates_through: updatesThrough} : {}),
    source_url: snapshot?.source_url ?? null,
    notes: [...freshness.notes, ...entityCaveats(updatesThrough, {fileDate: snapshot?.file_date, backfillAt: snapshot?.api_backfill_at}), ...skipped, ...(incomplete ? [QUARANTINE_UNREAD_NOTE] : []), ...(Number(snapshot?.total_records) > TOTAL_RECORDS_CAP ? [TOTAL_RECORDS_CAPPED_NOTE] : [])],
    ...(incomplete ? {incomplete: true} : {}),
  };
  if (!snapshot?.file_date) return {summary: entityNoMatchSummary(null), status: "not_loaded", totalRecords: 0, entityData: [], page, size, ...provenance};
  const rows: Row[] = JSON.parse(snapshot.records);
  const possible = name && snapshot.total_records === 0 ? await possibleNameMatches(db, {
    table: "entities", kind: "entities", columns: ["legal_business_name", "dba_name"],
    projection: ["entity_id", "uei", "cage_code", "legal_business_name", "dba_name", "state", "city", "zip_code", "address_line_1"],
    where: buildFilters(true).w.map(w => w.replaceAll("e.", "entities.")), values: buildFilters(true).p, query: name, snapshot, nameIndexDb,
  }) : {};
  const entityData = rows.map(row => entity(row, sections, now, snapshot?.file_date, updatesThrough));
  const excluded = entityData.filter((e, i) => exclusionNote(e.entityRegistration, rows[i]?.active_exclusion_since)).length;
  if (excluded) provenance.notes.push(`${excluded} registration${excluded === 1 ? " on this page has" : "s on this page have"} an active exclusion in SAM.gov's daily exclusions list although the registration's exclusionStatusFlag says N (see exclusionStatusNote). SAM.gov's entity record can lag its exclusions list; check search_exclusions and SAM.gov.`);
  const exceptionCodes = entityData.filter(e => e.assertions?.goodsAndServices?.naicsList?.some?.((n: Row) => n?.sbaSmallBusinessNote === LEGACY_EXCEPTION_NOTE)).length;
  if (exceptionCodes) provenance.notes.push(`${exceptionCodes} registration${exceptionCodes === 1 ? " on this page lists" : "s on this page list"} NAICS codes with size-standard exceptions (such as 541330, 541519 or 541715) whose small-business status is not given (see sbaSmallBusinessNote). Do not read a missing flag as small or not small; check SAM.gov.`);
  const sbaGap = entityData.filter(e => e.sbaCertificationNote).length;
  if (sbaGap && !sba) provenance.notes.push(`${sbaGap} registration${sbaGap === 1 ? " on this page was" : "s on this page were"} last updated March 18-30, 2026, and SAM.gov's monthly file leaves out most SBA certifications for those (see sbaCertificationNote). Do not read a missing SBA certification as not certified; check SAM.gov.`);
  if (sba && !snapshot?.api_backfill_at) provenance.notes.push(SBA_GAP_FILTER_NOTE);
  const expiredSinceFile = entityData.filter(e => e.entityRegistration?.registrationStatusNote).length;
  if (expiredSinceFile) {
    provenance.notes.push(`${expiredSinceFile} registration${expiredSinceFile === 1 ? "" : "s"} on this page ${expiredSinceFile === 1 ? "is" : "are"} listed as Active in ${updatesThrough ? `this data (updated through ${updatesThrough})` : `the ${snapshot.file_date} file`} but ${expiredSinceFile === 1 ? "has" : "have"} passed ${expiredSinceFile === 1 ? "its" : "their"} registrationExpirationDate since then, so ${expiredSinceFile === 1 ? "it is" : "they are"} shown as Inactive (see registrationStatusNote). The Active filter and totalRecords still follow the file. Confirm current status on SAM.gov.`);
  }
  return {...(snapshot.total_records === 0 ? {summary: entityNoMatchSummary(snapshot.file_date)} : {}), ...possible, ...totals(snapshot.total_records), entityData, page, size, ...provenance};
}
