// User keywords as an FTS5 query over title, description, opportunity number,
// agency name and assistance listing number: every word and quoted phrase must
// match, and words after a minus or NOT must not. Every term is a quoted string of
// letters and digits, so nothing a caller types is read as query syntax.
//
// The index holds words as written (schema.sql), so "organic" never finds
// "organization". A word's plural or singular, and the joined, hyphenated and spaced
// spellings of a compound, are added here, to the query.
import {ToolError} from "./args.ts";
import {note, type Note, type NoteCode} from "./notes.ts";

// ---------- plurals ----------

/** Forms no rule gives. Words in one entry find each other. */
const IRREGULAR = `child children|person persons people peoples|man men|woman women|foot feet|tooth teeth|goose geese|mouse mice|louse lice
leaf leaves|life lives|wolf wolves|knife knives|half halves|shelf shelves|calf calves|loaf loaves|hoof hooves
analysis analyses|crisis crises|diagnosis diagnoses|prognosis prognoses|hypothesis hypotheses|thesis theses|synthesis syntheses|axis axes
criterion criteria|phenomenon phenomena|curriculum curricula curriculums|bacterium bacteria|symposium symposia symposiums|consortium consortia consortiums
index indices indexes|matrix matrices|appendix appendices|vertex vertices|alga algae|larva larvae|fungus fungi|stimulus stimuli|nucleus nuclei|alumnus alumni
gas gases|bus buses|lens lenses|bias biases|atlas atlases|campus campuses|virus viruses|quiz quizzes
human humans|german germans|roman romans|hbcu hbcus|tcu tcus|mou mous|hsi hsis|msi msis|sti stis|aanapisi aanapisis|tsunami tsunamis`;
const FORMS = new Map(IRREGULAR.split(/[|\n]/).flatMap(entry => {
  const words = entry.split(" ");
  return words.map(word => [word, words] as const);
}));

/** Words whose form with or without the last "s" is another word (AIDS and aid, DOE and does), or that have one form. */
const NO_PLURAL = new Set(("aid aids new news doe does mean means good goods custom customs humanity humanities security securities "
  + "mar mars sar sars species series less always perhaps sometimes headquarters").split(" "));

/** Nouns in -ic. Other pairs in -ic and -ics are different words: economic and economics. */
const IC_NOUNS = new Set(("clinic topic subtopic fabric epidemic pandemic metric critic mechanic antibiotic plastic hispanic characteristic ceramic mosaic "
  + "cosmetic narcotic statistic comic graphic picnic relic tactic tropic medic academic arctic biologic therapeutic synthetic organic").split(" "));

/** A word with its ordinary plural and singular forms, itself first. Forms that are no word at all find nothing and do no harm. */
export function pluralForms(word: string): string[] {
  const w = word.toLowerCase();
  if (!/^\p{L}{3,}$/u.test(w) || NO_PLURAL.has(w)) return [w];
  const forms = FORMS.get(w);
  if (forms) return [w, ...forms.filter(form => form !== w)];
  if (w.length > 4 && w.endsWith("man")) return [w, `${w.slice(0, -2)}en`];
  if (w.length > 4 && w.endsWith("men")) return [w, `${w.slice(0, -2)}an`, `${w}s`];
  // "womens", "childrens": an apostrophe left out.
  if (/^(?:wo)?mens$|^childrens$/.test(w)) return [w, ...FORMS.get(w.slice(0, -1))!];
  if (w.length > 3 && w.endsWith("s") && !/(?:ss|us|is)$/.test(w)) {
    const one = w.slice(0, -1);
    if (one.endsWith("ic") && !IC_NOUNS.has(one)) return [w];
    if (w.endsWith("ies")) return w.length > 4 ? [w, `${w.slice(0, -3)}y`, one] : [w, one];
    return /(?:ss|x|z|ch|sh|..o)es$/.test(w) || (w.length > 6 && w.endsWith("uses")) ? [w, one, w.slice(0, -2)] : [w, one];
  }
  if (w.endsWith("ic") && !IC_NOUNS.has(w)) return [w];
  if (/[^aeiou]y$/.test(w)) return [w, `${w.slice(0, -1)}ies`];
  if (/(?:s|x|z|ch|sh)$/.test(w)) return [w, `${w}es`];
  return w.endsWith("o") ? [w, `${w}s`, `${w}es`] : [w, `${w}s`];
}

// ---------- compounds ----------

/** Compounds the file writes joined and as two words, other than those PREFIX covers. */
const COMPOUNDS = new Map(`health care|child care|day care|care giver|web site|web page|home page|data set|data base|meta data|field work|on line|off line|on going|on site|off site|on board
life cycle|life span|life long|life saving|fund raising|clean up|start up|follow up|scale up|close out|set up|back up|time frame|time line|time scale|first hand|well being|cross cutting
government wide|state wide|nation wide|world wide|country wide|community wide|system wide|range wide|wide spread|long standing|long term|real time|year long|stand alone|run off|wrap around|drop out
ground water|storm water|waste water|fresh water|salt water|near shore|off shore|stream flow|flood plain|salt marsh|water borne|food borne|vector borne|air borne|water shed|water body
grass roots|grant making|policy maker|policy making|decision maker|decision making|peace building|peace keeping|team building|front line|ground breaking|main stream|like minded|man made|hand held
work force|work place|work plan|work flow|work space|work group|work shop|course work|stake holder|land owner|home owner|home ownership|small holder|farm worker|farm land|forest land|grass land|crop land|range land|wild land|wet land
after school|mid career|mid life|life style|north east|north west|south east|south west|space flight|space craft|air craft|air space|test bed|tool kit|road map|white paper|key word|hot spot|green house|base line|bench mark
market place|break through|trade off|side walk|by product|audio visual|spatio temporal|pro social|e mail|e book|war fighting|war fighter|fire fighter|fire fighting|wild fire|wild life|round table|knowledge base|school wide|co op`
  .split(/[|\n]/).map(entry => [entry.replace(" ", ""), entry]));

/** First parts that are written joined, hyphenated and apart in front of almost any word: nonprofit, non-profit, non profit. */
const PREFIX = /^(non|pre|post|multi|anti|inter|intra|trans|counter|over|under|co|re|sub|micro|nano|bio|eco|geo|cyber|socio|psycho|neuro|semi|bi|tri|tele|agro)(\p{L}{4,})$/u;
/** "over time" is not "overtime". */
const NOT_COMPOUND = new Set(["overtime"]);

/** A joined compound as two words, or null: "nonprofits" to "non profits". */
function apart(joined: string): string | null {
  for (const form of pluralForms(joined)) {
    const known = COMPOUNDS.get(form);
    if (known) return known;
  }
  const match = NOT_COMPOUND.has(joined) ? null : joined.match(PREFIX);
  return match && `${match[1]} ${match[2]}`;
}

/** The index splits words at punctuation, so "non-profit" is two words in it, and "COVID19" and "COVID-19" are
 * different. Returns the other spelling of a word, joined or apart. Joined words are taken apart where
 * letters meet digits, except where that leaves a lone letter beside a lone digit ("B2") or an "a" or "i":
 * those mostly match outline numbers. */
function otherSpelling(parts: string[], hyphenated: boolean): string | null {
  if (parts.length === 1) {
    if (/^\p{L}+$/u.test(parts[0])) return apart(parts[0].toLowerCase());
    const split = parts[0].split(/(?<=\p{L})(?=\p{N})|(?<=\p{N})(?=\p{L})/u);
    if (split.length !== 2 || split.some(part => /^[ai]$/i.test(part)) || (split[0].length === 1 && split[1].length === 1)) return null;
    return split.join(" ");
  }
  if (!hyphenated) return null;
  const joined = parts.join("");
  const letters = parts.filter(part => /^\p{L}+$/u.test(part)).length;
  const digits = parts.filter(part => /^\p{N}+$/u.test(part)).length;
  return joined.length > 2 && letters && (letters === parts.length || (parts.length === 2 && digits === 1)) ? joined : null;
}

// ---------- the query ----------

/** Endings tried for word* on an index of word stems, where the typed letters may go past the stem. */
const ENDINGS = ["e", "ed", "ing", "ion", "ions", "ional", "or", "er", "al", "y", "ies", "ity", "ment"];

/** Every way to write one term, as FTS5 strings: plural and singular of its last word, and its other spelling. */
function alternatives(parts: string[], other: string | null, prefix: boolean, stemmed: boolean): string[] {
  const out = [parts, ...(other ? [other.split(" ")] : [])].flatMap(words => {
    const start = words.slice(0, -1).map(word => `${word} `).join("");
    const last = words.at(-1)!;
    if (!prefix) return pluralForms(last).map((form, i) => `"${start}${i ? form : last}"`);
    return [`"${start}${last}"*`, ...(stemmed ? ENDINGS.map(ending => `"${start}${last}${ending}"`) : [])];
  });
  return [...new Set(out)];
}
const anyOf = (list: string[]): string => (list.length > 1 ? `(${list.join(" OR ")})` : list[0]);

/** Words every opportunity could carry, and small words: not required unless quoted, or nothing else is asked for. */
const FILLER = new Set(("a an the of for to in on at by with from and into about as is are be that this these those their its my our your i we "
  + "grant grants funding opportunity opportunities").split(" "));

/** A filler word that means something beside its neighbor: "hepatitis A", "land grant", "opportunity zones". */
function meaningful(word: string, before: string, after: string, mixedCase: boolean): boolean {
  if (/^a$/i.test(word)) return (word === "A" && mixedCase && before !== "") || /^(?:hepatitis|vitamin|part|type|influenza|title)$/i.test(before);
  if (/^grants?$/i.test(word)) return /^(?:land|sea|space|block)$/i.test(before);
  if (/^opportunit/i.test(word)) return /^zones?$/i.test(after) || /^(?:equal|economic|educational|employment)$/i.test(before);
  return false;
}

const FIELD = /^(title|description|synopsis|summary|number|opportunity(?:_?number|_?title)?|agency(?:_?name)?|cfda|aln|keywords?|text|status|category|eligibility|instrument|type):/i;
const DASH = "-\u2212\u2013";
const LEADING_DASH = new RegExp(`^[${DASH}]`);
const HYPHENATED = new RegExp(`^[\\p{L}\\p{N}\\p{M}]+(?:[${DASH}\u2010\u2011][\\p{L}\\p{N}\\p{M}]+)+$`, "u");
// A quoted phrase or an opening parenthesis (with a minus before it or not), a closing one or a bar, or a run of anything else up to a space or a separator.
const TOKEN = new RegExp(`([${DASH}]?)["\u201c\u201d]([^"\u201c\u201d]*)["\u201c\u201d](\\*?)|([${DASH}]?\\(|[)|])|([^\\s"\u201c\u201d()|/\\\\,;+=<>\\[\\]{}]+)`, "g");

interface Term {
  parts: string[];
  /** As typed, for notes. */
  shown: string;
  quoted: boolean;
  hyphenated: boolean;
  prefix: boolean;
  excluded: boolean;
}

/** `stemmed`: the index in use still holds word stems (one built before the index held whole words). */
export function keywordQuery(keywords: string, stemmed = false): {match: string; notes: Note[]} {
  const terms: Term[] = [];
  const ignored = new Set<string>();
  const notes: Note[] = [];
  const say = (code: NoteCode, text: string) => { if (!notes.some(made => made === text)) notes.push(note(code, text)); };
  let not = false; // the next term is one to leave out
  let group = false; // inside "-( ... )" or "NOT ( ... )"
  const add = (text: string, quoted: boolean, prefix: boolean, excluded: boolean, hyphenated = false) => {
    const parts = text.replace(/[^\p{L}\p{N}\p{M}]+/gu, " ").trim().split(" ");
    if (!parts[0]) return;
    // "NOT the lung" is about the lung.
    if (not && !quoted && parts.length === 1 && FILLER.has(parts[0].toLowerCase())) return;
    let star = prefix;
    if (star && parts.join("").length < 3) {
      say("keywords_symbol_ignored", `* was ignored after ${JSON.stringify(parts.join(" "))}: it needs at least three letters or digits before it.`);
      star = false;
    }
    terms.push({parts, shown: parts.join(" ") + (star ? "*" : ""), quoted, hyphenated, prefix: star, excluded: excluded || not || group});
    not = false;
  };

  const text = keywords.replace(/(?<=\d),(?=\d{3})/g, ".").replace(/(?<![\p{L}\p{N}])not for profit(?![\p{L}\p{N}])/giu, match => match.replaceAll(" ", "-"));
  for (const [, minus, phrase, star, mark, typed] of text.matchAll(TOKEN)) {
    if (phrase !== undefined) {
      add(phrase, true, star !== "" || phrase.trimEnd().endsWith("*"), minus !== "");
      continue;
    }
    if (mark) {
      if (mark === "|" && !group) ignored.add("|");
      if (mark.endsWith("(") && (not || mark.length > 1)) [group, not] = [true, false];
      if (mark === ")") group = false;
      continue;
    }
    let word = typed;
    let excluded = LEADING_DASH.test(word);
    if (excluded) word = word.slice(1);
    const field = word.match(FIELD);
    if (field) {
      say("keywords_symbol_ignored", `${field[0]} was ignored in keywords: words are looked for in the title, description, opportunity number, agency name and assistance listing number together.`);
      word = word.slice(field[0].length);
      if (!word) {
        not ||= excluded;
        continue;
      }
    }
    if (excluded && /^\p{N}/u.test(word)) {
      say("keywords_symbol_ignored", `${JSON.stringify(typed)} was read as ${JSON.stringify(word)}, a number to look for; write NOT ${word} to leave it out.`);
      excluded = false;
    }
    for (const piece of word.split(":")) {
      if (/^(?:AND|OR|NOT|NEAR|or|not)$/.test(piece)) {
        // Models often write "a AND b"; every word is already required.
        if (piece === "NOT") not = true;
        else if (piece === "not") say("keywords_symbol_ignored", '"not" was left out of the search. To leave out a word, write -word or NOT word.');
        else if (piece !== "AND" && !group) ignored.add(piece.toUpperCase());
        continue;
      }
      // "R&D" is one term; "food&nutrition" is two.
      const joined = /^[^&]{1,3}&[^&]{1,3}$/.test(piece) ? [piece] : piece.split("&");
      for (const part of joined) {
        const bare = part.replace(/^[^\p{L}\p{N}*]+|[^\p{L}\p{N}\p{M}*]+$/gu, "").replace(/['\u2019]s$/iu, "");
        const inner = bare.replace(/\*+$/, "");
        if (/[*?^~]/.test(inner)) say("keywords_symbol_ignored", "*, ?, ^ and ~ were ignored inside or before a word in keywords; only a * at the end of a word works, for every word that starts that way.");
        add(inner, false, inner !== bare, excluded, HYPHENATED.test(inner));
      }
    }
  }
  if (not) say("keywords_symbol_ignored", "NOT was ignored at the end of keywords: no word follows it.");
  if ((text.match(/["\u201c\u201d]/g)?.length ?? 0) % 2) say("keywords_symbol_ignored", "A quotation mark in keywords has no partner, so the words after it were not read as a phrase.");

  const wanted = terms.filter(term => !term.excluded);
  const left = terms.filter(term => term.excluded);
  if (!wanted.length) {
    throw new ToolError(left.length ? "keywords only says what to leave out. Add at least one word to look for, e.g. cancer -lung."
      : "keywords has no searchable words. Use words or numbers, e.g. rural health.");
  }
  const mixedCase = /\p{Ll}/u.test(keywords);
  const plain = (term: Term | undefined) => (term && !term.quoted && term.parts.length === 1 ? term.parts[0] : "");
  let kept = wanted.filter((term, i) => term.quoted || term.prefix || term.parts.length > 1 || !FILLER.has(term.parts[0].toLowerCase())
    || meaningful(term.parts[0], plain(wanted[i - 1]), plain(wanted[i + 1]), mixedCase));
  // Nothing but such words: they are what is asked for.
  if (!kept.length) kept = wanted;
  const small = [...new Set(wanted.filter(term => !kept.includes(term)).map(term => term.shown.toLowerCase()))].filter(word => word !== "and");
  if (small.length) {
    say("keywords_filler_dropped", `Not required in keywords: ${small.map(word => JSON.stringify(word)).join(", ")}. Every opportunity could carry ${small.length > 1 ? "such words" : "such a word"}; put a word in double quotes to require it.`);
  }

  const query = (list: Term[]): string[] => {
    const out: string[] = [];
    for (let i = 0; i < list.length; i++) {
      const {parts, quoted, hyphenated, prefix} = list[i];
      const own = anyOf(alternatives(parts, quoted ? null : otherSpelling(parts, hyphenated), prefix, stemmed));
      // Two words side by side that are one compound: "health care" also finds "healthcare".
      const [first, second] = [plain(list[i]), plain(list[i + 1])];
      const pair = first && second && !prefix && wanted.indexOf(list[i + 1]) === wanted.indexOf(list[i]) + 1 ? (first + second).toLowerCase() : "";
      if (pair && (/^\p{L}\p{N}{2,}$/u.test(pair) ? !/^[ai]$/i.test(first) : apart(pair)?.startsWith(`${first.toLowerCase()} `))) {
        const next = list[++i];
        const both = `${own} AND ${anyOf(alternatives(next.parts, null, next.prefix, stemmed))}`;
        out.push(`((${both}) OR ${alternatives([pair], null, next.prefix, stemmed).join(" OR ")})`);
      } else out.push(own);
    }
    return [...new Set(out)];
  };
  let match = query(kept).join(" AND ");
  if (left.length) {
    // One NOT over all of them: a chain of NOTs nests, and FTS5 limits the depth.
    const terms = left.flatMap(term => alternatives(term.parts, term.quoted ? null : otherSpelling(term.parts, term.hyphenated), term.prefix, stemmed));
    match = `(${match}) NOT ${anyOf([...new Set(terms)])}`;
    say("keywords_exclusion", `Opportunities that mention ${[...new Set(left.map(term => JSON.stringify(term.shown)))].join(" or ")} were left out${stemmed ? ", with those that hold a word of the same root" : ""}.`);
  }
  if (ignored.size) {
    notes.unshift(note("keywords_or_ignored", `${[...ignored].join(" and ")} ${ignored.size === 1 ? "was" : "were"} ignored in keywords: every word must match. Run separate searches for alternatives.`));
  }
  return {match, notes};
}
