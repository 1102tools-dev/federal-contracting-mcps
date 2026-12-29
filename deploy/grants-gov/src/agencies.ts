// Which agencies a caller's text names. Grants.gov files each opportunity under
// an agency code such as HHS-NIH11 with that office's own name, so the text is
// matched against codes and names here (and the everyday names in
// agency-names.ts), and the search then uses the codes.
import {FILED_ELSEWHERE, FILED_UNDER, GENERAL, MISREAD, NAMES, PART_OF, REMARKS, type Office} from "./agency-names.ts";

export interface Agency {
  code: string;
  name: string | null;
  top: string | null;
  topName: string | null;
}

/** An office with no code of its own, and the codes its opportunities are filed under. */
export interface Unfiled {
  office: Office;
  codes: string[];
  /** The agencies those codes are, or none when they are every agency. */
  agencies: Agency[];
}

export interface Match {
  /** Every code searched: the agencies named and the offices under them. */
  codes: string[];
  /** Those of them searched whole; the rest only for the offices in `unfiled`. */
  whole: string[];
  unfiled: Unfiled[];
  /** The agencies searched whole, the outermost ones only. */
  named: Agency[];
  /** What a reader needs to know about the match, in sentences. */
  remarks: string[];
  /** Whether the text was read as a list of agencies, and the parts of it that matched none. */
  list: boolean;
  unmatched: string[];
  /** Nothing matched because the text is only words like "service". */
  general: boolean;
}

/** The remark when no name matched and these only have a word that starts with the text. */
export const PARTIAL = "No agency has that exact name; these have a word that starts with it.";

/** The spelling both sides are compared in: lower case, no punctuation, no "the", "and" or leading "U.S.", no
 * plural s on longer words, "X Department" as "department of X", and an embassy as the mission the file has. */
function normal(text: string): string {
  const plain = text.toLowerCase().replace(/^\s*(?:the\s+)?u\.\s?s\.\s*/, "us ").replace(/(?:\p{L}\.){2,}/gu, dotted => dotted.replaceAll(".", ""))
    .replace(/['\u2019]/g, "").replace(/[^\p{L}\p{N}]+/gu, " ").trim();
  return plain.split(" ").filter(word => word !== "the" && word !== "and")
    .map(word => word === "dept" ? "department" : word === "admin" ? "administration" : word.length > 4 ? word.replace(/(?<!s)s$/, "") : word).join(" ")
    .replace(/^(?:us|u s|united state(?: of america)?)(?: |$)/, "").replace(/^embassy (?:in |to )?/, "mission to ")
    .replace(/^department (?!of )/, "department of ").replace(/^(.+) department$/, "department of $1");
}
const holds = (text: string, part: string) => ` ${text} `.includes(` ${part} `);
const bare = (text: string) => text.replace(/\d+$/, "");
/** Whether a code is the one given or under it. */
const under = (code: string, parent: string) =>
  parent.endsWith("*") ? code.startsWith(parent.slice(0, -1)) : code === parent || code.startsWith(`${parent}-`);

const KNOWN = new Map(NAMES.flatMap(([codes, names]) => names.map((name): [string, string[]] => [normal(name), codes])));
const OFFICES = new Map(FILED_UNDER.flatMap(([codes, offices]) => offices.flatMap(office =>
  [office.short, office.name, ...office.also ?? []].map((text): [string, {codes: string[]; office: Office}] => [normal(text), {codes, office}]))));

const GENERAL_WORDS = new Set([...[...GENERAL].map(normal), "for", "of"]);
/** Words after an agency's name that are no part of it: "NSF grants". */
const TRAILING = /(?:^|\s+)(?:awards?|funding|funds?|grants?|opportunit(?:y|ies)|programs?|and|or)[\s.,;:!?]*$/i;
function trimmed(text: string): string {
  let rest = text;
  while (TRAILING.test(rest)) rest = rest.replace(TRAILING, "");
  return rest;
}
const LIST = /\s*[,;]\s*(?:and|or)\s+|\s+(?:and|or)\s+|\s*[,;&|/+]\s*/gi;
/** The most parts read as a list, and the most one name in it may span: matching costs more with each. */
const MAX_PARTS = 10;
const MAX_RUN = 4;
const CONJUNCTION = /\s(?:and|or)\s|&/i;
/** Where each part of a list starts and ends. */
function listParts(text: string): {from: number; to: number}[] {
  const parts: {from: number; to: number}[] = [];
  let from = 0;
  for (const {index, 0: {length}} of text.matchAll(LIST)) {
    parts.push({from, to: index});
    from = index + length;
  }
  return [...parts, {from, to: text.length}];
}

interface Entry {
  agency: Agency;
  key: string;
  name: string;
  /** The file may have cut the name short: it keeps 50 characters. */
  cut: boolean;
  parts: string[];
}
interface Hit {
  codes: Set<string>;
  /** Set when the codes are to be searched for this office only. */
  office?: Office;
  remarks: string[];
}

class Names {
  readonly agencies: Agency[];
  readonly entries: Entry[];
  /** Top-level codes and their names. */
  readonly tops: Map<string, string>;
  private readonly topKeys: Set<string>;
  /** What parts of the text at hand were read as. */
  private readonly read = new Map<string, Hit[] | null>();
  private readonly searched = new Map<string, string[]>();

  constructor(agencies: Agency[]) {
    this.agencies = agencies;
    this.entries = agencies.map(agency => ({agency, key: normal(agency.code), name: normal(agency.name ?? ""), cut: (agency.name?.length ?? 0) >= 49,
      parts: agency.code.split("-").map(normal)}));
    this.tops = new Map(agencies.flatMap(({top, topName}): [string, string][] => top === null ? [] : [[top, topName ?? top]]));
    this.topKeys = new Set([...this.tops.keys()].map(normal));
  }

  private hit(test: (entry: Entry) => boolean, remarks: string[] = []): Hit | null {
    const codes = this.entries.filter(test).map(entry => entry.agency.code);
    if (!codes.length) return null;
    return {codes: new Set(this.agencies.map(agency => agency.code).filter(code => codes.some(parent => under(code, parent)))), remarks};
  }

  /** A well-known office with no code of its own. */
  private filed(plain: string): Hit | null {
    const known = OFFICES.get(plain);
    const found = known && this.hit(entry => known.codes.some(parent => under(entry.agency.code, parent)));
    return found ? {...found, office: known.office} : null;
  }

  /** The agency an abbreviation, code or department name stands for outright. */
  private exact(plain: string, remark = true): Hit | null {
    const within = (codes: string[], remarks: string[] = []) => this.hit(entry => codes.some(parent => under(entry.agency.code, parent)), remarks);
    const known = KNOWN.get(plain);
    const found = (known && within(known))
      ?? this.filed(plain)
      ?? this.hit(entry => entry.key === plain)
      ?? within([...this.tops].filter(([code, name]) => [normal(code), normal(name)].some(text => text === plain || text === `department of ${plain}`)).map(([code]) => code))
      // "HHS-NIH" for HHS-NIH11, and the start of longer codes ("HHS-OS").
      ?? this.hit(entry => bare(entry.key) === plain)
      ?? (plain.includes(" ") ? this.hit(entry => entry.key.startsWith(`${plain} `)) : null);
    if (!found || !remark || plain.includes(" ")) return found;
    const others = this.outermost(this.entries.filter(entry => entry.parts.includes(plain) && !found.codes.has(entry.agency.code)).map(entry => entry.agency.code));
    if (others.length) {
      found.remarks.push(`${others.length === 1 ? "Another office has" : "Other offices have"} the same letters in ${others.length === 1 ? "its code and is" : "their codes and are"} not included: `
        + `${listed(others)}. To search ${others.length === 1 ? "it" : "one"} instead, use that code.`);
    }
    return found;
  }

  /** Codes and names that hold the text as whole words; the whole of a name the file cut short counts. */
  private worded(plain: string): Hit | null {
    const single = !plain.includes(" ");
    const words = plain.split(" ");
    // "USAID Kenya" for "Kenya USAID-Nairobi".
    const top = !single && words.some(word => this.topKeys.has(word));
    const every = (name: string) => words.every(word => holds(name, word));
    return this.hit(({agency, name, cut, parts}) => parts.some(part => part === plain || (single && plain.length > 1 && bare(part) === plain))
        || holds(name, plain) || (top && every(name)) || (cut && plain.startsWith(name)) || (agency.topName !== null && holds(normal(agency.topName), plain)))
      // The same words in another order.
      ?? (single ? null : this.hit(({name}) => every(name)));
  }

  /** Two names together ("USDA Forest Service", "National Institutes of Health (NIH)"): what both of them cover. */
  private joined(plain: string): Hit[] | null {
    const words = plain.split(" ");
    for (let i = 1; i < words.length; i++) {
      const [head, tail] = [words.slice(0, i), words.slice(i)].map(part => normal(part.join(" "))).map(part => part ? this.exact(part) ?? this.worded(part) : null);
      if (!head || !tail) continue;
      const codes = new Set([...head.codes].filter(code => tail.codes.has(code)));
      if (!codes.size) continue;
      const offices = [...new Set([head.office, tail.office])].filter(office => office !== undefined);
      return offices.length ? offices.map(office => ({codes, office, remarks: []})) : [{codes, remarks: []}];
    }
    return null;
  }

  /** One name, with or without words such as "grants" after it. */
  private strict(text: string): Hit[] | null {
    let found = this.read.get(text);
    if (found === undefined) this.read.set(text, found = this.strictly(text));
    return found;
  }
  private strictly(text: string): Hit[] | null {
    const plain = normal(text);
    const exact = plain && this.exact(plain);
    if (exact) return [exact];
    if (isGeneral(normal(trimmed(text)))) return null;
    const worded = this.worded(plain);
    if (worded) return [worded];
    const rest = trimmed(text);
    const known = rest !== text && this.exact(normal(rest));
    return known ? [known] : this.joined(plain) ?? (rest !== text ? this.strict(rest) : null);
  }

  /** A list in which every part names an agency outright, each the longest run that does ("NIH, Health and Human
   * Services"). "HHS and NIH" is both; "HHS, NIH" and "HHS/NIH" are no list but NIH within HHS. */
  private outright(text: string): Hit[] | null {
    const named = (part: string) => {
      const plain = normal(part);
      // "HHS and NIH" is not the code HHS-NIH11.
      const code = CONJUNCTION.test(part) && this.entries.some(({key}) => bare(key) === plain || `${key} `.startsWith(`${plain} `));
      return plain && !code ? this.exact(plain) ?? this.hit(entry => entry.name === plain) : null;
    };
    if (named(text)) return null;
    const parts = listParts(trimmed(text));
    if (parts.length === 1 || parts.length > MAX_PARTS) return null;
    const hits: Hit[] = [];
    let joined = false;
    for (let i = 0; i < parts.length;) {
      let end = Math.min(parts.length, i + MAX_RUN);
      let found: Hit | null = null;
      for (; end > i; end--) {
        if ((found = named(trimmed(text.slice(parts[i].from, parts[end - 1].to))))) break;
      }
      if (!found) return null;
      if (i && CONJUNCTION.test(text.slice(parts[i - 1].to, parts[i].from))) joined = true;
      hits.push(found);
      i = end;
    }
    // Two departments may share the offices of one that are filed under the other.
    const apart = (a: Hit, b: Hit) => {
      const shared = [...a.codes].filter(code => b.codes.has(code));
      return !shared.length || (shared.length < Math.min(a.codes.size, b.codes.size)
        && Object.entries(FILED_ELSEWHERE).some(([top, codes]) => a.codes.has(top) !== b.codes.has(top) && shared.every(code => codes.includes(code))));
    };
    return hits.length > 1 && (joined || hits.every((hit, i) => hits.slice(0, i).every(other => apart(hit, other)))) ? hits : null;
  }

  /** A list of names less exact, and the parts of it that name none. */
  private listOf(text: string): {hits: Hit[]; unmatched: string[]} | null {
    const parts = listParts(text);
    if (parts.length === 1 || parts.length > MAX_PARTS) return null;
    const hits: Hit[] = [];
    const unmatched: string[] = [];
    for (let i = 0; i < parts.length;) {
      let end = Math.min(parts.length, i + MAX_RUN);
      let found: Hit[] | null = null;
      while (end > i && !(found = this.strict(text.slice(parts[i].from, parts[end - 1].to)))) end--;
      if (found) hits.push(...found);
      else {
        const missed = text.slice(parts[i].from, parts[i].to).trim();
        if (missed) unmatched.push(missed);
      }
      i = found ? end : i + 1;
    }
    return hits.length ? {hits, unmatched} : null;
  }

  /** Agencies for these codes that are under no other of them; a department with nothing left out is named as one. */
  outermost(codes: Iterable<string>): Agency[] {
    const all = new Set(codes);
    const whole = new Map([...this.tops].filter(([top]) => {
      const own = this.agencies.filter(agency => agency.top === top);
      return (own.length > 1 || own[0].code === top) && own.every(({code}) => all.has(code));
    }));
    // The Office of Science goes without saying in the Department of Energy.
    const within = (top: string | null) => top !== null && whole.has(PART_OF[top]);
    // Nor do a department's offices filed under others.
    const elsewhere = new Set(Object.entries(FILED_ELSEWHERE).flatMap(([top, codes]) => whole.has(top) ? codes : []));
    const tops = [...whole].filter(([code]) => !within(code)).map(([code, name]): Agency => ({code, name, top: code, topName: name}));
    const rest = this.agencies.filter(({code, top}) => all.has(code) && !(top !== null && whole.has(top)) && !within(top) && !elsewhere.has(code)
      && ![...all].some(parent => parent !== code && under(code, parent)));
    return [...tops, ...rest].sort((a, b) => a.code < b.code ? -1 : 1);
  }

  match(text: string): Match {
    this.read.clear();
    const plain = normal(text);
    const bracketed = /^(.+?)\s*[([]([^()[\]]+)[)\]]\s*$/.exec(text);
    const outright = this.outright(text);
    let hits = outright ?? this.strict(text) ?? (bracketed && (this.strict(bracketed[1]) ?? this.strict(bracketed[2])));
    let unmatched: string[] = [];
    let list = outright !== null;
    const general = !hits && /\p{L}/u.test(text) && isGeneral(normal(trimmed(text)));
    if (!hits && !general) {
      const found = this.listOf(text);
      if (found) ({hits, unmatched} = found);
      list = found !== null;
    }
    // Failing those, the start of a word ("Oceanograph"), unless the text is an abbreviation.
    if (!hits && !general && plain.length >= 3 && !/^\s*[A-Z]{1,6}\s*$/.test(text)) {
      const start = /[^s]s\W*$/i.test(text) && !plain.endsWith("s") ? `${plain}s` : plain;
      const found = this.hit(({agency, name}) => [name, normal(agency.topName ?? "")].some(each => ` ${each}`.includes(` ${start}`)),
        [PARTIAL]);
      if (found) hits = [found];
    }
    if (!hits) return {codes: [], whole: [], unfiled: [], named: [], remarks: [], list: false, unmatched: [], general};
    const inOrder = (codes: Set<string>) => this.agencies.map(agency => agency.code).filter(code => codes.has(code));
    const whole = new Set(hits.filter(hit => !hit.office).flatMap(hit => [...hit.codes]));
    const named = this.outermost(whole);
    const unfiled = [...new Map(hits.filter(hit => hit.office && [...hit.codes].some(code => !whole.has(code))).map(hit => [hit.office, hit])).values()]
      .map(({office, codes}): Unfiled => ({office: office!, codes: inOrder(codes), agencies: codes.size === this.agencies.length ? [] : this.outermost(codes)}));
    const roots = new Set([...named, ...unfiled.flatMap(({agencies}) => agencies)].map(agency => agency.code));
    const remarks = [...hits.flatMap(hit => hit.remarks), ...(plain === normal(MISREAD[0]) ? [MISREAD[1]] : []),
      ...Object.entries(REMARKS).filter(([code]) => roots.has(code)).map(([, remark]) => remark)];
    return {codes: inOrder(new Set(hits.flatMap(hit => [...hit.codes]))), whole: inOrder(whole), unfiled, named, remarks: [...new Set(remarks)],
      list: list && (named.length + unfiled.length > 1 || unmatched.length > 0), unmatched, general: false};
  }

  /** The codes a search for this one covers. */
  covered(code: string): string[] {
    let codes = this.searched.get(code);
    if (!codes) {
      const found = this.exact(normal(code), false)!.codes;
      this.searched.set(code, codes = this.agencies.map(agency => agency.code).filter(each => found.has(each)));
    }
    return codes;
  }
}

/** Agencies as the notes write them. */
export function listed(agencies: Agency[], most = 10): string {
  const shown = agencies.slice(0, most).map(({code, name, topName}) => `${name ?? code}${topName && topName !== name ? `, ${topName}` : ""} (${code})`).join("; ");
  return `${shown}${agencies.length > most ? `; and ${agencies.length - most} more` : ""}`;
}

/** Whether text (in the compared spelling) is only words that many agencies have in their names, or none. */
const isGeneral = (plain: string) => plain.split(" ").every(word => !word || GENERAL_WORDS.has(word));

/** One load's agencies, read once. */
const kept = new WeakMap<Agency[], Names>();
function names(agencies: Agency[]): Names {
  let found = kept.get(agencies);
  if (!found) kept.set(agencies, found = new Names(agencies));
  return found;
}

export const matchAgencies = (text: string, agencies: Agency[]): Match => names(agencies).match(text);

export interface AgencyGroup {
  code: string;
  name: string;
  count: number;
}

/** Codes counted in the department they belong to and in the one they are filed under, when that department is a group here. */
export const countedTwice = (groups: {code: string}[]): string[] => groups.flatMap(({code}) => FILED_ELSEWHERE[code] ?? []);

/** Counts for whole departments and independent agencies, from the count for each code. Each opportunity is in one group,
 * except those of FILED_ELSEWHERE, which are in two. */
export function byDepartment(counts: Map<string, number>, agencies: Agency[]): OfficeGroup[] {
  const all = names(agencies);
  const tops = new Set(agencies.filter(({code, top}) => top !== null && counts.has(code)).map(({top}) => {
    const whole = PART_OF[top!];
    return whole && all.tops.has(whole) ? whole : top!;
  }));
  for (const [top, codes] of Object.entries(FILED_ELSEWHERE)) if (all.tops.has(top) && codes.some(code => counts.has(code))) tops.add(top);
  return [...tops].map(code => {
    const codes = all.covered(code);
    return {code, name: all.tops.get(code)!, count: sum(codes, counts), codes, part_of: null};
  });
}

export interface OfficeGroup extends AgencyGroup {
  codes: string[];
  /** The nearest group that holds all of this one, if any. */
  part_of: string | null;
}

/** Counts for each code with opportunities of its own, the offices under it included, as a search for the code counts them. */
export function byOffice(counts: Map<string, number>, agencies: Agency[]): OfficeGroup[] {
  const all = names(agencies);
  const groups = new Map<string, OfficeGroup>();
  for (const {code, name} of agencies) {
    if (!counts.has(code)) continue;
    const codes = all.covered(code);
    const key = codes.join();
    // One agency under two codes (AmeriCorps) is one group.
    if (!groups.has(key)) groups.set(key, {code, name: name ?? code, count: sum(codes, counts), codes, part_of: null});
  }
  const bySize = [...groups.values()].sort((a, b) => a.codes.length - b.codes.length);
  bySize.forEach((group, i) => {
    group.part_of = bySize.slice(i + 1).find(other => other.codes.length > group.codes.length && other.codes.includes(group.code) && !FILED_ELSEWHERE[other.code]?.includes(group.code))?.code ?? null;
  });
  return bySize;
}

const sum = (codes: string[], counts: Map<string, number>) => codes.reduce((total, code) => total + (counts.get(code) ?? 0), 0);
