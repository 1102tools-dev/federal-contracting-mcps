// Which agencies a caller's text names. Grants.gov files each opportunity under
// an agency code such as HHS-NIH11 with that office's own name, so the text is
// matched against codes and names here, and the search then uses the codes.

export interface Agency {
  code: string;
  name: string | null;
  top: string | null;
  topName: string | null;
}

/** Everyday names whose Grants.gov top-level codes differ. USDOT is the Treasury (Transportation is DOT); PAMS is the Department of Energy's Office of Science. */
const ALIASES: Record<string, string[]> = {
  "doj": ["USDOJ"], "justice": ["USDOJ"], "department of justice": ["USDOJ"],
  "treasury": ["USDOT"], "department of treasury": ["USDOT"],
  "doe": ["DOE", "PAMS"], "energy": ["DOE", "PAMS"], "department of energy": ["DOE", "PAMS"],
  "dow": ["DOD"], "department of war": ["DOD"], "americorps": ["CNCS", "AC"],
  "state": ["DOS"], "state department": ["DOS"], "department of state": ["DOS"],
};

const words = (text: string) => ` ${text.toLowerCase().replace(/\bdept\b/g, "department").replace(/[^\p{L}\p{N}]+/gu, " ").trim()} `;

/** The agencies named (`named`) and every code to search: those and the offices under them. */
export function matchAgencies(text: string, agencies: Agency[]): {codes: string[]; named: Agency[]} {
  const asked = words(text).replace(/^ (?:the |u s )+/, " ");
  const plain = asked.trim();
  if (!plain) return {codes: [], named: []};
  const code = text.trim().toUpperCase();
  // A whole department ("Energy", "Department of Energy", "DOE") means that department only, not every office with the word in its name.
  const tops = new Set(ALIASES[plain] ?? agencies.filter(agency => agency.top !== null && agency.topName !== null
    && [plain, `department of ${plain}`, `department of the ${plain}`].includes(words(agency.topName).trim())).map(agency => agency.top!));
  // "NIH" names HHS-NIH11: a whole code, its first parts, or one part with or without trailing digits.
  const byCode = (agency: Agency) => {
    const own = agency.code.toUpperCase();
    return own === code || own.split("-").some(part => part === code || (/^[A-Z]{2,}$/.test(code) && part.replace(/\d+$/, "") === code));
  };
  const named = (test: (name: string) => boolean) => agencies.filter(agency =>
    byCode(agency) || (agency.name !== null && test(words(agency.name))) || (agency.topName !== null && test(words(agency.topName))));
  // Otherwise codes and whole words; failing those, the start of a word ("Oceanograph").
  let hits = tops.size ? agencies.filter(agency => agency.top !== null && tops.has(agency.top)) : named(name => name.includes(asked));
  if (!hits.length && plain.length >= 3) hits = named(name => name.includes(` ${plain}`));
  const wanted = hits.map(agency => agency.code);
  const inside = (own: string) => wanted.some(parent => own === parent || own.startsWith(`${parent}-`));
  const codes = agencies.map(agency => agency.code).filter(inside);
  // Named in the note: the outermost ones only.
  const outer = hits.filter(agency => !wanted.some(parent => agency.code !== parent && agency.code.startsWith(`${parent}-`)));
  return {codes, named: outer};
}
