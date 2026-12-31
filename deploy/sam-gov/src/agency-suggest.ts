/** Closest real SAM.gov agency and office names for agency text that matched no notice.
 *
 *  SAM.gov abbreviates office names in many ways ("NAVSUP FLT LOG CTR NORFOLK" for what people write
 *  "NAVSUP FLC Norfolk"), so agency text can match nothing while the office posts every week
 *  (December 2026: 0 against 126). No spelling list can cover them all; instead a search whose agency text
 *  matched nothing names the closest current names, so the answer is never a bare zero. */

import type {Database} from "./tools.ts";

/** Words that say nothing about which agency is meant. */
const STOPWORDS = new Set(["OF", "THE", "AND", "FOR", "AT", "IN", "ON", "TO", "US", "U", "S", "USA", "UNITED", "STATES", "DEPARTMENT", "DEPT", "OFFICE", "OFC"]);

/** Common SAM.gov abbreviations, each read as the full words. */
const ABBREVIATIONS: Record<string, string[]> = {
  FLC: ["FLEET", "LOGISTICS", "CENTER"], FLT: ["FLEET"], LOG: ["LOGISTICS"], LOGS: ["LOGISTICS"],
  CTR: ["CENTER"], CNTR: ["CENTER"], CENTRE: ["CENTER"], CMD: ["COMMAND"], COMD: ["COMMAND"],
  DIST: ["DISTRICT"], ENDIST: ["ENGINEER", "DISTRICT"], ENGR: ["ENGINEER"], ENGRS: ["ENGINEER"], ENG: ["ENGINEER"],
  HQ: ["HEADQUARTERS"], HQS: ["HEADQUARTERS"], DIV: ["DIVISION"], SVC: ["SERVICE"], SVCS: ["SERVICE"], SERV: ["SERVICE"],
  ACQ: ["ACQUISITION"], CONTR: ["CONTRACTING"], CONT: ["CONTRACTING"], CONTRACTS: ["CONTRACTING"], CONTRACT: ["CONTRACTING"],
  MGMT: ["MANAGEMENT"], MGT: ["MANAGEMENT"], SYS: ["SYSTEMS"], SYST: ["SYSTEMS"], ADMIN: ["ADMINISTRATION"],
  NATL: ["NATIONAL"], NAT: ["NATIONAL"], INTL: ["INTERNATIONAL"], REG: ["REGIONAL"], RGN: ["REGION"], REGL: ["REGIONAL"],
  SUP: ["SUPPLY"], SPT: ["SUPPORT"], SUPP: ["SUPPORT"], MAINT: ["MAINTENANCE"], MED: ["MEDICAL"], HOSP: ["HOSPITAL"],
  FAC: ["FACILITIES"], FACS: ["FACILITIES"], OPS: ["OPERATIONS"], OPNS: ["OPERATIONS"], TECH: ["TECHNOLOGY"],
  RES: ["RESEARCH"], DEV: ["DEVELOPMENT"], LAB: ["LABORATORY"], LABS: ["LABORATORY"], PROC: ["PROCUREMENT"],
  NAV: ["NAVAL"], NAVY: ["NAVAL"], AF: ["AIR", "FORCE"], AFB: ["AIR", "FORCE", "BASE"], BN: ["BATTALION"],
  NSWC: ["NAVAL", "SURFACE", "WARFARE", "CENTER"], NUWC: ["NAVAL", "UNDERSEA", "WARFARE", "CENTER"],
  NAWC: ["NAVAL", "AIR", "WARFARE", "CENTER"], NAWCAD: ["NAVAL", "AIR", "WARFARE", "CENTER", "AIRCRAFT", "DIVISION"],
  NAVAIR: ["NAVAL", "AIR"], NAVSEA: ["NAVAL", "SEA"], NAVFAC: ["NAVAL", "FACILITIES"], FT: ["FORT"], MT: ["MOUNT"],
  GEN: ["GENERAL"], FED: ["FEDERAL"], CORP: ["CORPS"], VAMC: ["VA", "MEDICAL", "CENTER"], NCO: ["NETWORK", "CONTRACTING"],
};

/** More words users cut short in agency names. */
const SHORTENED: Record<string, string[]> = {
  COMM: ["COMMISSION", "COMMAND"], DEF: ["DEFENSE"], INFO: ["INFORMATION"], INST: ["INSTITUTE"], OFF: ["OFFICE"],
  PROG: ["PROGRAM"], SEC: ["SECURITY"], TRANS: ["TRANSPORTATION"], VET: ["VETERANS"], ENVIRON: ["ENVIRONMENTAL"],
};

/** The full words a shortened word (upper case) begins: ADMIN -> ADMINISTRATION, LAB -> LABORATORY (never LABOR). */
export function abbreviatedWords(word: string): string[] {
  const full = Object.hasOwn(ABBREVIATIONS, word) && ABBREVIATIONS[word].length === 1 ? ABBREVIATIONS[word] : [];
  return [...full, ...(Object.hasOwn(SHORTENED, word) ? SHORTENED[word] : [])].filter(w => w.startsWith(word));
}

/** Words of a name: upper case, punctuation dropped, abbreviations spelled out, plurals made singular. */
export function nameTokens(text: string): string[] {
  const out: string[] = [];
  for (const raw of text.toUpperCase().replace(/&/g, " AND ").split(/[^A-Z0-9]+/)) {
    if (!raw) continue;
    for (let w of ABBREVIATIONS[raw] ?? [raw]) {
      if (w.length > 3 && w.endsWith("S") && !w.endsWith("SS")) w = w.slice(0, -1);
      if (!STOPWORDS.has(w)) out.push(w);
    }
  }
  return [...new Set(out)];
}

export interface NameCount {name: string; count: number}

/** Up to `limit` names closest to `agency`: most of its words matched, then fewest extra words, then most notices. */
export function closestAgencyNames(agency: string, names: NameCount[], limit = 5): string[] {
  const want = nameTokens(agency);
  if (!want.length) return [];
  const scored: {name: string; count: number; hit: number; extra: number}[] = [];
  for (const {name, count} of names) {
    const have = nameTokens(name);
    if (!have.length) continue;
    const set = new Set(have);
    let hit = 0;
    for (const w of want) if (set.has(w) || (w.length >= 4 && have.some(h => h.length >= 4 && (h.startsWith(w) || w.startsWith(h))))) hit++;
    if (!hit) continue;
    // At least half the words (and all of a one- or two-word text but one) must match.
    if (hit < Math.max(1, Math.ceil(want.length / 2))) continue;
    scored.push({name, count, hit, extra: have.length - hit});
  }
  scored.sort((a, b) => (b.hit - a.hit) || (a.extra - b.extra) || (b.count - a.count) || a.name.localeCompare(b.name));
  return scored.slice(0, limit).map(s => s.name.replace(/\s+/g, " "));
}

type CacheLike = {match(k: Request): Promise<Response | undefined>; put(k: Request, r: Response): Promise<void>};

let memo: {key: string; names: NameCount[]} | null = null;

/** Every current department, sub-tier and office name with its notice count. Built once per load (keyed by the
 *  load's source hash) from the opp_facets covering index, kept in memory and in the edge cache, so a search that
 *  matched nothing reads it from there instead of scanning notices. */
export async function currentAgencyNames(db: Database): Promise<NameCount[]> {
  let key = "unknown";
  try {
    const s = await db.prepare("SELECT value FROM load_status WHERE key = 'source_sha256' LIMIT 1").bind().all<{value: string}>();
    const raw = s.results[0]?.value;
    if (raw) key = String(JSON.parse(raw));
  } catch { /* fall through with "unknown" */ }
  // Without a load hash (a table never loaded) nothing is kept, so a later load is never answered from old names.
  if (memo && key !== "unknown" && memo.key === key) return memo.names;
  const cache = (globalThis as {caches?: {default?: CacheLike}}).caches?.default;
  const cacheKey = new Request(`https://explorer-cache.sam.1102tools.com/agency-names-v1/${encodeURIComponent(key)}`);
  if (cache && key !== "unknown") {
    const hit = await cache.match(cacheKey).catch(() => undefined);
    if (hit) {
      const names = await hit.json().catch(() => null) as NameCount[] | null;
      if (Array.isArray(names)) {
        memo = {key, names};
        return names;
      }
    }
  }
  const res = await db.prepare(
    "SELECT department, sub_tier, office, COUNT(*) AS n FROM opportunities INDEXED BY opp_facets WHERE is_latest = 1 GROUP BY department, sub_tier, office",
  ).bind().all<{department: string | null; sub_tier: string | null; office: string | null; n: number}>();
  const counts = new Map<string, number>();
  for (const r of res.results) {
    for (const v of [r.department, r.sub_tier, r.office]) {
      if (!v) continue;
      const name = v.replace(/\s+/g, " ").trim();
      counts.set(name, (counts.get(name) ?? 0) + Number(r.n ?? 0));
    }
  }
  const names = [...counts.entries()].map(([name, count]) => ({name, count}));
  if (key !== "unknown") memo = {key, names};
  if (cache && key !== "unknown") {
    await cache.put(cacheKey, new Response(JSON.stringify(names), {
      headers: {"Content-Type": "application/json", "Cache-Control": "public, max-age=86400"},
    })).catch(() => {});
  }
  return names;
}

const archivedMemo = new Map<string, NameCount[]>();

/** Every department, sub-tier and office name on a latest-version archived notice (counts not kept), read
 *  from one archive shard. Built once per archive load (keyed by the shard's place and load stamp), kept in
 *  memory and in the edge cache, so a search whose agency text is in no name can skip the archive scan. Throws
 *  when the shard cannot be read; the caller then searches as before. */
export async function archivedAgencyNames(historyDb: Database, shard = 0): Promise<NameCount[]> {
  const s = await historyDb.prepare("SELECT key, value FROM history_status WHERE key IN ('loaded_at', 'file_date', 'retention_cutoff_posted_date')")
    .bind().all<{key: string; value: string}>();
  const loaded = s.results.map(r => `${r.key}=${r.value}`).sort().join("&");
  if (!loaded) throw new Error("archive shard has no load stamp");
  const stamp = `shard${shard}&${loaded}`;
  const hit = archivedMemo.get(stamp);
  if (hit) return hit;
  const cache = (globalThis as {caches?: {default?: CacheLike}}).caches?.default;
  const cacheKey = new Request(`https://explorer-cache.sam.1102tools.com/archived-agency-names-v1/${encodeURIComponent(stamp)}`);
  if (cache) {
    const cached = await cache.match(cacheKey).catch(() => undefined);
    if (cached) {
      const names = await cached.json().catch(() => null) as NameCount[] | null;
      if (Array.isArray(names) && names.length) {
        archivedMemo.set(stamp, names);
        return names;
      }
    }
  }
  const res = await historyDb.prepare(
    "SELECT department, sub_tier, office FROM archived_opportunities INDEXED BY arch_facets WHERE is_latest = 1 GROUP BY department, sub_tier, office",
  ).bind().all<{department: string | null; sub_tier: string | null; office: string | null}>();
  const seen = new Set<string>();
  for (const r of res.results) {
    for (const v of [r.department, r.sub_tier, r.office]) {
      if (v) seen.add(v.replace(/\s+/g, " ").trim());
    }
  }
  const names = [...seen].map(name => ({name, count: 0}));
  if (!names.length) throw new Error("archive shard has no agency names");
  if (archivedMemo.size >= 4) archivedMemo.clear();
  archivedMemo.set(stamp, names);
  if (cache) {
    await cache.put(cacheKey, new Response(JSON.stringify(names), {
      headers: {"Content-Type": "application/json", "Cache-Control": "public, max-age=86400"},
    })).catch(() => {});
  }
  return names;
}

/** One department / sub-tier / office combination on a latest-version archived notice, as written in the archive. */
export type AgencyTriple = [department: string | null, sub_tier: string | null, office: string | null];

const tripleMemo = new Map<string, AgencyTriple[]>();

/** Every department / sub-tier / office combination on a latest-version archived notice (about 3,700 in December
 *  2026), exactly as written, from one archive shard. Kept per archive load like archivedAgencyNames. Throws when
 *  the shard cannot be read; the caller then searches as before. */
export async function archivedAgencyTriples(historyDb: Database, shard = 0): Promise<AgencyTriple[]> {
  const s = await historyDb.prepare("SELECT key, value FROM history_status WHERE key IN ('loaded_at', 'file_date', 'retention_cutoff_posted_date')")
    .bind().all<{key: string; value: string}>();
  const loaded = s.results.map(r => `${r.key}=${r.value}`).sort().join("&");
  if (!loaded) throw new Error("archive shard has no load stamp");
  const stamp = `shard${shard}&${loaded}`;
  const hit = tripleMemo.get(stamp);
  if (hit) return hit;
  const cache = (globalThis as {caches?: {default?: CacheLike}}).caches?.default;
  const cacheKey = new Request(`https://explorer-cache.sam.1102tools.com/archived-agency-triples-v1/${encodeURIComponent(stamp)}`);
  const keep = (triples: AgencyTriple[]) => {
    if (tripleMemo.size >= 4) tripleMemo.clear();
    tripleMemo.set(stamp, triples);
    return triples;
  };
  if (cache) {
    const cached = await cache.match(cacheKey).catch(() => undefined);
    const triples = cached ? await cached.json().catch(() => null) as AgencyTriple[] | null : null;
    if (Array.isArray(triples) && triples.length) return keep(triples);
  }
  const res = await historyDb.prepare(
    "SELECT department, sub_tier, office FROM archived_opportunities INDEXED BY arch_facets WHERE is_latest = 1 GROUP BY department, sub_tier, office",
  ).bind().all<{department: string | null; sub_tier: string | null; office: string | null}>();
  const triples = res.results.map((r): AgencyTriple => [r.department, r.sub_tier, r.office]);
  if (!triples.length) throw new Error("archive shard has no agency names");
  if (cache) {
    await cache.put(cacheKey, new Response(JSON.stringify(triples), {
      headers: {"Content-Type": "application/json", "Cache-Control": "public, max-age=86400"},
    })).catch(() => {});
  }
  return keep(triples);
}

/** Closest current names for agency text that matched nothing; [] when none come close or the list can't be read. */
export async function agencySuggestions(db: Database, agency: string | undefined): Promise<string[]> {
  if (!agency?.trim()) return [];
  try {
    return closestAgencyNames(agency, await currentAgencyNames(db));
  } catch {
    return [];
  }
}

/** The note for a search whose agency text matched nothing. */
export function agencySuggestionNote(agency: string, names: string[]): string {
  const shown = JSON.stringify(agency.trim());
  if (!names.length) {
    return `No current SAM.gov department, sub-tier or office name comes close to agency ${shown}. SAM.gov abbreviates office names (e.g. "NAVSUP FLT LOG CTR NORFOLK"); try a shorter part of the name, the agency's acronym, or the department.`;
  }
  return `No notice matched agency ${shown} as written. SAM.gov abbreviates office names; the closest current names are: ${names.map(n => JSON.stringify(n)).join(", ")}. Retry with one of them as agency.`;
}

/** For tests: forget the in-memory name list. */
export function resetAgencyNameMemo(): void {
  memo = null;
  archivedMemo.clear();
}
