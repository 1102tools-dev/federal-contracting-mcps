// Program titles of assistance listings. Grants.gov's daily file gives each opportunity's listing numbers but no
// titles. Some descriptions write one out ("CFDA 19.040 - Public Diplomacy Programs"), and a title is used only when
// several descriptions give the same one; for most numbers there is none, and the number stays the label.
import type {Database} from "./tools.ts";

/** The newest descriptions read for each number. */
const READ = 40;
/** Descriptions that must seem to give a title, and how many of them must agree on it, which must also be more than half. */
const TITLED = 5;
const AGREE = 3;

const SMALL = /^(?:of|and|for|the|in|to|on|with|&|or|from|through)$/i;
/** What follows a number and is not its title. */
const NOT_TITLE = new RegExp("^(?:funding|eligib|anticipat|appropriat|individual|award|appl|contact|deadline|type|total|amount|single|cost|author|date|release|announce|length|federal|cfda|catalog|assistance|note|key|background|purpose"
  + "|open|clos|post|estimat|number|opportunity|the|this|an?|in|is|of|for|and|or|to|on|with|public law|statut|legis|agency|issu|notice|summary|description|maximum|minimum|require|call)(?![a-z]{0,3} (?:and|of|for) )", "i");
/** Where the next part of a description begins, run on after the title. */
const NEXT_PART = /\s(?:single source|funding instrument|(?:usgs )?point of contact|brief program|cost sharing or|cfda|catalog of|date|deadline|appropriation|public law)(?![\p{L}\p{N}]).*$|\s*\(.*$/iu;

/** The words right after a number that are written like a title, or null. */
function titleWords(after: string): string[] | null {
  // "Conservation.This program" has lost its space.
  const text = after.replace(/\s+/g, " ").replace(/(?<=\p{Ll})\.(?=\p{Lu})/gu, ". ");
  const start = text.match(/^\)?\s*(?:[-\u2013\u2014:,]\s*|\s)["\u201c]?(?=\p{Lu})/u);
  if (!start) return null;
  const words: string[] = [];
  for (const word of text.slice(start[0].length).split(" ")) {
    const core = word.replace(/[,;.:)"\u201d(]+$/, "");
    if (!core || !(/^[\p{Lu}(]/u.test(word) || SMALL.test(core))) break;
    const ends = core !== word && !word.endsWith(",");
    words.push(ends ? core : word);
    if (ends) break;
  }
  return NOT_TITLE.test(words.join(" ")) ? null : words;
}

/** The title most of these texts give, each beginning right after the number; null when too few agree. */
export function agreedTitle(texts: string[]): string | null {
  const counts = new Map<string, {text: string; n: number; words: number}>();
  let titled = 0;
  for (const text of texts) {
    const words = titleWords(text);
    if (!words) continue;
    titled++;
    for (let i = 2; i <= words.length; i++) {
      const start = words.slice(0, i).join(" ").replace(/,$/, "");
      const key = start.toLowerCase().replaceAll("&", "and");
      const seen = counts.get(key);
      if (seen) seen.n++;
      else counts.set(key, {text: start, n: 1, words: i});
    }
  }
  if (titled < TITLED) return null;
  const [best] = [...counts.values()].filter(({n}) => n >= AGREE && n * 2 > titled).sort((a, b) => b.words - a.words);
  if (!best) return null;
  const words = best.text.replace(NEXT_PART, "").split(" ");
  while (words.length && SMALL.test(words.at(-1)!)) words.pop();
  // "Assistance for Programs" is cut short: the texts part ways in the middle of the title.
  if (words.length < 2 || /^(?:for|of)$/i.test(words.at(-2)!)) return null;
  const title = words.join(" ").replace(/,$/, "");
  // The law a grant is made under, often cited right after the number, is not the program.
  return /^(?:\S+ ){1,6}Act$/.test(title) ? null : title;
}

/** Titles for some listing numbers, from the few descriptions that name each, found through the keyword index. */
export async function listingTitles(db: Database, numbers: string[]): Promise<Map<string, string>> {
  const wanted = numbers.filter(number => /^\d{2}\.[0-9A-Z]+$/.test(number));
  if (!wanted.length) return new Map();
  const {results} = await db.prepare("SELECT j.value AS number, substr(g.description, instr(g.description, j.value) + length(j.value), 160) AS after FROM json_each(?) j CROSS JOIN grants g "
    + `ON g.id IN (SELECT rowid FROM grants_fts WHERE grants_fts MATCH 'description : "' || replace(j.value, '.', ' ') || '"' ORDER BY rowid DESC LIMIT ${READ}) WHERE instr(g.description, j.value) > 0`)
    .bind(JSON.stringify(wanted)).all();
  const texts = new Map<string, string[]>();
  for (const {number, after} of results) texts.set(number, [...texts.get(number) ?? [], after]);
  return new Map([...texts].flatMap(([number, found]) => {
    const title = agreedTitle(found);
    return title ? [[number, title] as const] : [];
  }));
}
