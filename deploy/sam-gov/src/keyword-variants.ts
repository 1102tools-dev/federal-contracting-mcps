/** Other spellings to suggest when a notice keyword search finds few or no notices.
 *
 *  The keyword index matches words as written, so "cyber security" and "cybersecurity", "defence" and "defense",
 *  or "R&D" and "research and development" find different notices. Searches are never widened silently: an
 *  answer with few matches names the other spellings in this list, and the person or model decides whether to
 *  search them. Keep the list short and reviewed; each entry is one group of spellings of the same thing, and
 *  "|" joins spellings the index already reads alike ("A&E" and "A/E" are both the words "a" "e"). */
export const KEYWORD_VARIANTS: readonly (readonly string[])[] = [
  // Compound words
  ["cyber security", "cybersecurity"],
  ["health care", "healthcare"],
  ["child care", "childcare"],
  ["life cycle", "lifecycle"],
  ["work force", "workforce"],
  ["data base", "database"],
  ["web site", "website"],
  // Abbreviations
  ["A&E|A/E", "architect-engineer"],
  ["O&M", "operations and maintenance"],
  ["R&D", "research and development"],
  ["IDIQ", "indefinite delivery indefinite quantity"],
  ["BPA", "blanket purchase agreement"],
  ["AI", "artificial intelligence"],
  // British spellings
  ["defence", "defense"],
  ["programme", "program"],
  ["centre", "center"],
  ["labour", "labor"],
  ["organisation", "organization"],
  ["catalogue", "catalog"],
  ["aluminium", "aluminum"],
  // Possessives (suggested only: "women's" is never widened to women-owned set-asides)
  ["owner's representative", "owners representative"],
];

/** A search with fewer matches than this gets other-spelling suggestions. */
export const FEW_MATCHES = 10;

/** One whitespace-separated keyword word as compared with the list: lower case, curly apostrophes straight,
 *  surrounding quotes and punctuation dropped (inner "&", "/", "'" and "-" kept). */
function norm(word: string): string {
  return word.toLowerCase().replace(/[\u2018\u2019]/g, "'").replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "");
}

/** Keywords rewritten with each other spelling from the list, at most `max`, in list order. Undefined spellings
 *  and the keywords themselves are never returned. */
export function keywordSuggestions(keywords: string, max = 3): string[] {
  const raw = keywords.trim().split(/\s+/).filter(Boolean);
  const words = raw.map(norm);
  const out: string[] = [];
  for (const group of KEYWORD_VARIANTS) {
    const slots = group.map(slot => slot.split("|").map(s => s.split(/\s+/).map(norm)));
    for (let i = 0; i < slots.length; i++) {
      for (const spelling of slots[i]) {
        const at = findSpan(words, spelling);
        if (at < 0) continue;
        const span = raw.slice(at, at + spelling.length);
        const quoted = span[0].startsWith('"') && span[span.length - 1].endsWith('"');
        for (let j = 0; j < slots.length; j++) {
          if (j === i) continue;
          const replacement = group[j].split("|")[0];
          const text = [...raw.slice(0, at), quoted ? `"${replacement}"` : replacement, ...raw.slice(at + spelling.length)].join(" ");
          if (text.toLowerCase() !== keywords.trim().toLowerCase() && !out.includes(text)) out.push(text);
        }
      }
    }
  }
  return out.slice(0, max);
}

function findSpan(words: string[], spelling: string[]): number {
  for (let i = 0; i + spelling.length <= words.length; i++) {
    if (spelling.every((w, k) => words[i + k] === w)) return i;
  }
  return -1;
}
