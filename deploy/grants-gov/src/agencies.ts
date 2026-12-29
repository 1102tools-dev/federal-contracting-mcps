// Which agencies a caller's text names. Grants.gov files each opportunity under
// an agency code such as HHS-NIH11 with that office's own name, so the text is
// matched against codes and names here (and the everyday names in
// agency-names.ts), and the search then uses the codes.
import {FILED_UNDER, MISREAD, NAMES, PART_OF, REMARKS} from "./agency-names.ts";

export interface Agency {
  code: string;
  name: string | null;
  top: string | null;
  topName: string | null;
}

export interface Match {
  /** Every code to search: the agencies named and the offices under them. */
  codes: string[];
  /** The agencies named, the outermost ones only. */
  named: Agency[];
  /** What a reader needs to know about the match, in sentences. */
  remarks: string[];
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
const OFFICES = new Map(FILED_UNDER.flatMap(([codes, offices]) => offices.flatMap(([short, name]) =>
  [short, name].map((text): [string, {codes: string[]; name: string}] => [normal(text), {codes, name}]))));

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
  remarks: string[];
}

class Names {
  readonly agencies: Agency[];
  readonly entries: Entry[];
  /** Top-level codes and their names. */
  readonly tops: Map<string, string>;
  private readonly topKeys: Set<string>;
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

  /** The agency an abbreviation, code or department name stands for outright. */
  private exact(plain: string, remark = true): Hit | null {
    const within = (codes: string[], remarks: string[] = []) => this.hit(entry => codes.some(parent => under(entry.agency.code, parent)), remarks);
    const known = KNOWN.get(plain);
    const office = OFFICES.get(plain);
    const found = (known && within(known))
      ?? (office && within(office.codes, [`Grants.gov files ${office.name} opportunities under this agency, so all of the agency's are included. To narrow, add "${office.name}" to keywords.`]))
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
  private joined(plain: string): Hit | null {
    const words = plain.split(" ");
    for (let i = 1; i < words.length; i++) {
      const [head, tail] = [words.slice(0, i), words.slice(i)].map(part => normal(part.join(" "))).map(part => part ? this.exact(part) ?? this.worded(part) : null);
      if (!head || !tail) continue;
      const codes = new Set([...head.codes].filter(code => tail.codes.has(code)));
      if (codes.size) return {codes, remarks: [...new Set([...head.remarks, ...tail.remarks])].filter(remark => remark.startsWith("Grants.gov files"))};
    }
    return null;
  }

  private strict(text: string): Hit | null {
    const plain = normal(text);
    return plain ? this.exact(plain) ?? this.worded(plain) ?? this.joined(plain) : null;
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
    const tops = [...whole].filter(([code]) => !within(code)).map(([code, name]): Agency => ({code, name, top: code, topName: name}));
    const rest = this.agencies.filter(({code, top}) => all.has(code) && !(top !== null && whole.has(top)) && !within(top)
      && ![...all].some(parent => parent !== code && under(code, parent)));
    return [...tops, ...rest].sort((a, b) => a.code < b.code ? -1 : 1);
  }

  match(text: string): Match {
    const bracketed = /^(.+?)\s*[([]([^()[\]]+)[)\]]\s*$/.exec(text);
    let found = this.strict(text) ?? (bracketed && (this.strict(bracketed[1]) ?? this.strict(bracketed[2])));
    const plain = normal(text);
    // Failing those, the start of a word ("Oceanograph"), unless the text is an abbreviation.
    if (!found && plain.length >= 3 && !/^\s*[A-Z]{1,6}\s*$/.test(text)) {
      const start = /[^s]s\W*$/i.test(text) && !plain.endsWith("s") ? `${plain}s` : plain;
      found = this.hit(({agency, name}) => [name, normal(agency.topName ?? "")].some(each => ` ${each}`.includes(` ${start}`)),
        [PARTIAL]);
    }
    if (!found) return {codes: [], named: [], remarks: []};
    const named = this.outermost(found.codes);
    const roots = new Set(named.map(agency => agency.code));
    return {codes: this.agencies.map(agency => agency.code).filter(code => found.codes.has(code)), named,
      remarks: [...found.remarks, ...(plain === normal(MISREAD[0]) ? [MISREAD[1]] : []), ...Object.entries(REMARKS).filter(([code]) => roots.has(code)).map(([, remark]) => remark)]};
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

/** Counts for whole departments and independent agencies, from the count for each code. Each opportunity is in one group. */
export function byDepartment(counts: Map<string, number>, agencies: Agency[]): AgencyGroup[] {
  const all = names(agencies);
  const tops = new Set(agencies.filter(({code, top}) => top !== null && counts.has(code)).map(({top}) => {
    const whole = PART_OF[top!];
    return whole && all.tops.has(whole) ? whole : top!;
  }));
  return [...tops].map(code => ({code, name: all.tops.get(code)!, count: sum(all.covered(code), counts)}));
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
    group.part_of = bySize.slice(i + 1).find(other => other.codes.length > group.codes.length && other.codes.includes(group.code))?.code ?? null;
  });
  return bySize;
}

const sum = (codes: string[], counts: Map<string, number>) => codes.reduce((total, code) => total + (counts.get(code) ?? 0), 0);
