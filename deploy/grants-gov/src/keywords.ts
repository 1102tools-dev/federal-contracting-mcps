// User keywords as an FTS5 query over title, description, opportunity number,
// agency name and assistance listing number: every word and quoted phrase must
// match, and words after a minus or NOT must not. Every term is a quoted string of
// letters and digits, so nothing a caller types is read as query syntax.
//
// The index holds words as written (schema.sql), so "organic" never finds
// "organization". A word's plural or singular, a short list of words for the same subject
// (genetics, genetic), and the joined, hyphenated and spaced spellings of a compound, are
// added here, to the query.
import {ToolError} from "./args.ts";
import {exactTerm, hasMarks, plainTerm, type Exact} from "./exact.ts";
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

/** Plurals whose singular is mostly something else: "arts" is not "state-of-the-art", nor "public works" "public" and "work". The singular still finds them. */
const PLURAL_ONLY = new Set(["arts", "works"]);

/** Words for one subject: each finds the others, unless it is in quotes or left out with a minus. A reviewed list, not a
 * rule: a word is here only when both forms mean the same to someone looking for a grant. Kept apart on purpose, because
 * the second is far wider: education and educational, biology and biological, geology and geological (every record of the
 * Geological Survey), ecology and ecological, electronics and electronic, economics and economic. */
export const SAME_SUBJECT = `genetic genetics|genomic genomics|proteomic proteomics|metabolomic metabolomics|transcriptomic transcriptomics|epigenomic epigenomics|metagenomic metagenomics|pharmacogenomic pharmacogenomics
pediatric pediatrics|diagnostic diagnostics|robotic robotics|nurse nurses nursing|tribe tribes tribal|homeless homelessness|agriculture agricultural|disability disabilities disabled
pregnancy pregnancies pregnant|vaccine vaccines vaccination vaccinations|farm farms farmer farmers farming|mentor mentors mentoring mentorship mentorships|math mathematics mathematical|theater theaters theatre theatres|counseling counselling
psychology psychological|epidemiology epidemiologic epidemiological|neurology neurologic neurological|immunology immunologic immunological|hydrology hydrologic hydrological|archaeology archeology archaeological archeological`
  .split(/[|\n]/).map(entry => entry.split(" "));
const SUBJECTS = new Map(SAME_SUBJECT.flatMap(words => words.map(word => [word, words] as const)));

/** Nouns in -ic. Other pairs in -ic and -ics are different words: economic and economics. */
const IC_NOUNS = new Set(("clinic topic subtopic fabric epidemic pandemic metric critic mechanic antibiotic plastic hispanic characteristic ceramic mosaic "
  + "cosmetic narcotic statistic comic graphic picnic relic tactic tropic medic academic arctic biologic therapeutic synthetic organic").split(" "));

/** A word with its ordinary plural and singular forms, itself first. Forms that are no word at all find nothing and do no harm. */
export function pluralForms(word: string): string[] {
  const w = word.toLowerCase();
  if (!/^\p{L}{3,}$/u.test(w) || NO_PLURAL.has(w) || PLURAL_ONLY.has(w)) return [w];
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

/** Text as the index splits it. */
const wordsOf = (text: string): string[] => text.replace(/[^\p{L}\p{N}\p{M}]+/gu, " ").trim().split(" ");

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

/** First parts taken off a joined word inside a longer phrase. Fewer than PREFIX: "research" is not "re search". */
const PHRASE_PREFIX = /^(?:non|pre|post|multi|anti|sub)\p{L}{4,}$/u;
/** At most this many compounds of one phrase are looked for in their other spelling. */
const PHRASE_COMPOUNDS = 4;

/** The other spellings of a quoted phrase: of the one compound it is ("SF-424", "nonprofit", "health care"), or of each compound
 * in it and of all together ("non-profit organization", "SF-424 form", "FY 2026 budget"). */
function phraseSpellings(phrase: string): string[] {
  const pieces = phrase.split(/\s+/).map(piece => piece.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}\p{M}]+$/gu, "")).filter(Boolean);
  const other = (piece: string) => otherSpelling(wordsOf(piece), HYPHENATED.test(piece));
  if (pieces.length < 2) return pieces.flatMap(piece => other(piece) ?? []);
  const found: {at: number; size: number; text: string}[] = [];
  for (let i = 0; i < pieces.length && found.length < PHRASE_COMPOUNDS; i++) {
    const [piece, next] = [pieces[i], pieces[i + 1] ?? ""];
    const pair = (piece + next).toLowerCase();
    if (/^\p{L}+$/u.test(piece) && (/^\p{L}+$/u.test(next) ? apart(pair)?.startsWith(`${piece.toLowerCase()} `) : piece.length < 5 && /^\p{N}{2,}$/u.test(next))) {
      found.push({at: i++, size: 2, text: pair});
      continue;
    }
    const plain = /^\p{L}+$/u.test(piece) && !PHRASE_PREFIX.test(piece.toLowerCase()) && !pluralForms(piece).some(form => COMPOUNDS.has(form));
    const text = plain ? null : other(piece);
    if (text) found.push({at: i, size: 1, text});
  }
  const written = (changes: typeof found) => {
    const out = [...pieces];
    for (const {at, size, text} of [...changes].reverse()) out.splice(at, size, text);
    return out.join(" ");
  };
  return [...found.map(change => written([change])), ...(found.length > 1 ? [written(found)] : [])];
}

/** Stands for the comma inside a number: "25,000" is two words in the index, "25" and "000". */
const COMMA = "\u0002";

/** Fractions in one character, which are words of the index: "8 1/2" is "8 \u00bd" or "8\u00bd". */
const FRACTIONS: Record<string, string> = {"1/2": "\u00bd", "1/3": "\u2153", "2/3": "\u2154", "1/4": "\u00bc", "3/4": "\u00be"};
function fractionForms(text: string): string[] {
  const fraction = (gap: string) => text.replace(/(?<![\p{L}\p{N}/])(\d+[- ])?([123]\/[234])(?![\p{L}\p{N}/])/gu, (all, whole: string | undefined, typed: string) => (FRACTIONS[typed] ? `${whole ? whole.slice(0, -1) + gap : ""}${FRACTIONS[typed]}` : all));
  return [...new Set([fraction(" "), fraction("")])].filter(form => form !== text);
}

/** The other ways to write the numbers in a term: "$25,000" and "25000", and in a longer phrase "10% de minimis" and "10 percent
 * de minimis". The index drops "%", so on its own "15%" is the word "15". */
function numberForms(text: string): string[] {
  const amount = (from: string) => from
    .replace(/(?<![\p{L}\p{N}\p{M}.\u0002-])(?:[1-9]\d{3,11}|\d{1,3}(?:\u0002\d{3})+)(?![\p{L}\p{N}\p{M}\u0002-]|\.\d)/gu,
      number => (number.includes(COMMA) ? number.replaceAll(COMMA, "") : number.replace(/\B(?=(?:\d{3})+$)/g, COMMA)));
  const percent = (from: string) => (/\d ?(?:%|percent)$|^\d+ ?(?:%|percent)/i.test(from.trim()) && wordsOf(from.replace(/percent/i, "")).length < 2 ? from
    : from.replace(/(?<=\d) ?(%|percent(?![\p{L}\p{N}]))/giu, (_, sign) => (sign === "%" ? " percent" : "%")));
  return [amount(text), percent(text), percent(amount(text))].filter(form => form !== text);
}

/** Short terms written several ways, as the index splits each: "PhD" and "Ph.D.", "3D" and "3-D", "H1B" and "H-1B", "PreK" and "Pre-K". */
const SHORT_FORMS = [["phd", "ph d"], ["3d", "3 d"], ["h1b", "h 1b"], ["prek", "pre k"], ["us", "u s"], ["dc", "d c"], ["cfr", "c f r"]];

/** "Not for profit" is "nonprofit"; "for profit" alone is not. */
const NONPROFIT = /(?<=[" ])(?:non ?profit|not for profit)(?=s?[" ])/i;

/** A federal standard form, which announcements write "SF-424", "SF424", "Form 424", "Standard Form 424" and "Standard Form (SF) 424".
 * "Form" alone names one only with these numbers: Form 990 is another agency's. */
const GRANT_FORMS = "424|425|428|429|270|271|3881|lll";
const STANDARD_FORM = new RegExp("(?<![\\p{L}\\p{N}\\p{M}-])(?:standard forms? (?:\\(?sf\\)?[- ]?)?(\\d{2,4}|lll)|(?:forms? )?sf[- ]?(\\d{2,4}|lll)|forms? (" + GRANT_FORMS + "))([a-z]?)(?![\\p{L}\\p{N}\\p{M}*]|-[\\p{L}\\p{N}])", "giu");
const SF_NUMBER = /(?<=[" ])sf ?((?:\d{2,4}|lll)[a-z]?)(?=[" ])(?! \d)/i;
const isGrantForm = new RegExp(`^(?:${GRANT_FORMS})[a-z]?$`, "i");

/** One subject in two words: "cost share" and "cost sharing" find each other, in a longer phrase too. "Matching" is another word. */
const COST_SHARE = /(?<=")cost ?shar(?:e|es|ed|ing)(?=[" ])|(?<= )cost shar(?:e|es|ed|ing)(?=[" ])/i;
const COST_SHARES = ["cost share", "cost shares", "cost sharing", "cost shared", "costshare", "costsharing"];

/** An FTS5 string with the other ways to write a short term, 501(c)(3) or "cost share" in it. */
function spelled(string: string): string[] {
  if (COST_SHARE.test(string)) return COST_SHARES.map(form => string.replace(COST_SHARE, form));
  if (string.endsWith("*")) return [string];
  const tax = string.match(/(?<=[" ])501c(\d{1,2})(?=[" ])/);
  const form = string.match(SF_NUMBER);
  if (form) return [`sf ${form[1]}`, `sf${form[1]}`, `${isGrantForm.test(form[1]) ? "" : "standard "}form ${form[1]}`].map(text => string.replace(form[0], text));
  if (NONPROFIT.test(string)) return ["nonprofit", "non profit", "not for profit"].map(text => string.replace(NONPROFIT, text));
  if (tax) return [`501 c ${tax[1]}`, tax[0], `501c ${tax[1]}`, `501 c${tax[1]}`].map(form => string.replace(tax[0], form));
  for (const forms of SHORT_FORMS) {
    const found = string.match(new RegExp(`(?<=[" ])(?:${forms.join("|")})(?=[" ])`, "i"));
    if (found) return [string, ...forms.filter(form => form !== found[0].toLowerCase()).map(form => string.replace(found[0], form))];
  }
  return [string];
}

// ---------- the query ----------

/** Endings tried for word* on an index of word stems, where the typed letters may go past the stem. */
const ENDINGS = ["e", "ed", "ing", "ion", "ions", "ional", "or", "er", "al", "y", "ies", "ity", "ment"];

/** Every way to write one term, as FTS5 strings: plural and singular of its last word, its `others` (other spellings), and
 * (`related`) the words for the same subject. `heads`: for a quoted phrase, also the plural and singular of the word in front
 * of its first "of" or "for", where such a phrase takes its plural: "letters of intent", "requests for proposals". */
function alternatives(parts: string[], others: string[], prefix: boolean, stemmed: boolean, {related = false, heads = false} = {}): string[] {
  const out = [parts, ...others.map(wordsOf)].flatMap(words => {
    const last = words.at(-1)!;
    const head = heads ? words.findIndex((_, i) => i < words.length - 2 && /^(?:of|for)$/i.test(words[i + 1])) : -1;
    const starts = (head < 0 ? [""] : pluralForms(words[head])).map((form, i) => words.slice(0, -1).map((word, at) => `${i && at === head ? form : word} `).join(""));
    return starts.flatMap(start => {
      if (!prefix) return pluralForms(last).map((form, i) => `"${start}${i ? form : last}"`);
      return [`"${start}${last}"*`, ...(stemmed ? ENDINGS.map(ending => `"${start}${last}${ending}"`) : [])];
    });
  });
  if (related && !prefix && parts.length === 1) out.push(...(SUBJECTS.get(parts[0].toLowerCase()) ?? []).filter(word => word !== parts[0].toLowerCase()).map(word => `"${word}"`));
  return [...new Set(out.flatMap(spelled))];
}
const anyOf = (list: string[]): string => (list.length > 1 ? `(${list.join(" OR ")})` : list[0]);

/** Small words and words that say only that a grant is wanted: not required unless quoted, or nothing else is asked for. */
const FILLER = new Set(("a an the of for to in on at by with from and into about as is are be that this these those their its my our your i we "
  + "grant grants funding opportunity opportunities").split(" "));
const GRANT_WORD = /^(?:grants?|funding|opportunity|opportunities)$/i;

/** Words of a question or a request ("What grants are available for ..."), left out the same way. */
const ASKING = new Set("what which who whom whose how where when why any there available am me you can could would should do does did they".split(" "));
/** Typed in capitals among other words, these are names: the WHO. */
const NAMES = /^(?:WHO|CAN|AM|ME|DO|IT)$/;
/** Left out only in keywords that begin or end as a question or a request, since each can be a subject. */
const REQUEST = new Set("find show give tell list get help need want like know apply applying exist exists offer offered currently please seeking fund funds money it all some more trying interested hoping".split(" "));
/** What is asked for when nothing else is: "how to apply", "what does it fund". */
const ASKED = /^(?:apply|applying|funds?|money|help)$/i;
const REQUEST_START = /^(?:what|which|who|whom|where|when|how|why|can|could|do|does|is|are|find|show|give|tell|i|we|please|looking|searching|seeking)$/i;
/** Words that begin a request only when it goes on to grants: "list grants for", "help me find", but "help desk", "list of species". */
const MAYBE_REQUEST = /^(?:help|list|get|need)$/i;
const ON_THE_WAY = /^(?:me|us|my|our|with|a|an|the|any|all|some|more|of|to|open|upcoming|current|currently|available|active|new|federal|government)$/i;
function asksFor(words: string[]): boolean {
  if (REQUEST_START.test(words[0]) || (/^(?:search|look)$/i.test(words[0]) && /^for$/i.test(words[1] ?? ""))) return true;
  if (!MAYBE_REQUEST.test(words[0])) return false;
  const next = words.slice(1).find(word => !ON_THE_WAY.test(word)) ?? "";
  return GRANT_WORD.test(next) || /^find(?:ing)?$/i.test(next) || (!/^help$/i.test(words[0]) && !/^of$/i.test(words[1] ?? "") && words.some(word => GRANT_WORD.test(word)));
}
/** "Grants I can apply for", "grants to apply for museums": about applying for any grant. Not "invited to apply" or "apply machine learning". */
const canApply = (words: string[], i: number) => /^apply(?:ing)?$/i.test(words[i]) && (i === words.length - 1 || /^(?:for|to|by)$/i.test(words[i + 1]))
  && (/^(?:i|we|can|could|may|might|should|would|will)$/i.test(words[i - 1] ?? "") || (/^to$/i.test(words[i - 1] ?? "") && /^(?:grants?|funding|opportunity|opportunities|able|how)$/i.test(words[i - 2] ?? "")));
/** What the search leaves out as a status, not a subject: "open museum grants", "museum grants open". */
const STATUS_WORD = /^(?:open|upcoming|currently)$/i;
/** With "open" in front, a subject. */
const OPEN_SUBJECT = /^(?:access|air|architectures?|burning|burns?|data|design|education|educational|field|government|hardware|hearts?|innovation|knowledge|label|lands?|math|mathematics|minds?|ocean|oceans|pedagogy|pits?|publishing|radio|ran|research|resources?|schol[a-z]*|sciences?|sea|seas|skies|sky|societ(?:y|ies)|software|sourced?|sourcing|spaces?|standards?|streets?|systems?|technolog(?:y|ies)|text|textbooks?|topics?|water|waters|web|world)$/i;
/** Left out in front of "grants", "funding" or "opportunities": "upcoming grants for libraries". */
const WHICH_GRANTS = /^(?:all|upcoming|current|open|active|new|latest|recent|federal|government)$/i;
/** Left out in front of an assistance listing number: "ALN 10.310". */
const LISTING_WORD = /^(?:alns?|cfdas?|assistance|listings?|numbers?|no)$/i;
/** Left out in front of an opportunity number: "grant number R26AS00349", "FOA PAR-25-243". */
const NUMBER_WORD = /^(?:numbers?|nos?|num|id|foas?|nofos?|nofas?|announcements?)$/i;
/** An opportunity number: four digits or more, with letters or a hyphen, or five digits. Not COVID-19 or K-12. */
const isNumber = ({parts, quoted, hyphenated}: Term) => {
  const text = parts.join("");
  const digits = text.replace(/\P{N}/gu, "").length;
  return !quoted && digits > 3 && (parts.length === 1 || hyphenated) && (digits > 4 || hyphenated || digits < text.length);
};

/** Words a numeral or letter belongs to: "Phase I", "Title IV", "Attachment B", "vitamin D", "Type 1". The two are looked for side by side, and I and 1 are the same. */
const LABEL = new RegExp("^(?:phase|title|part|subpart|type|tier|level|stage|section|track|category|class|round|year|grade|chapter|cohort|region|war"
  + "|appendix|attachment|exhibit|annex|enclosure|addendum|amendment|schedule|form|table|figure|volume|module|factor|criterion|goal|objective|priority|topic|step|task|option|component|group"
  + "|vitamin|hepatitis|influenza)$", "i");
const isLabel = (word: string) => word !== "" && pluralForms(word).some(form => LABEL.test(form));
const NUMERAL = /^(?:[a-z]|[ivx]{2,4}|\d{1,2})$/i;
/** Longer numbers of a law or a form: "Section 106", "Section 1557", "Part 200", "Form 990". */
const LONG_NUMERAL = /^(?:sections? \d{3,4}|(?:parts?|forms?) \d{3})$/i;
const isNumeral = (label: string, word: string) => NUMERAL.test(word) || LONG_NUMERAL.test(`${label} ${word}`);
/** What follows the pronoun: "which form I need". */
const AFTER_I = /^(?:am|need|want|have|can|could|should|would|will|must|may|do|did|use|fill|file|submit|apply|like)$/i;
/** "Phase I-II" is phases I and II. */
const RANGE = /^[ivx]{1,4}[-\u2010-\u2013][ivx]{1,4}$/i;
const ROMAN = ["i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x"];
/** A numeral with its Roman or ordinary form: "I" and "1". */
function numerals(numeral: string): string[] {
  const other = ROMAN[Number(numeral) - 1] ?? (ROMAN.indexOf(numeral.toLowerCase()) + 1 || null);
  return other === null ? [numeral] : [numeral, String(other)];
}

/** The other ways a text gives a section or part of a law: "Sec. 504", "Sections 503 and 504", and for a part "2 CFR 200", "2 CFR \u00a7 200.306". */
function otherSections(label: string, number: string): string[] {
  if (/^sections?$/i.test(label)) return [`"sec ${number}"`, `NEAR("sections" "${number}", 4)`];
  return /^parts?$/i.test(label) ? [`"cfr ${number}"`, `"c f r ${number}"`, `NEAR("parts" "${number}", 4)`] : [];
}

/** A filler word that means something beside its neighbor: "hepatitis A", "Phase I", "land grant", "opportunity zones". */
function meaningful(word: string, before: string, after: string, mixedCase: boolean): boolean {
  if (/^i$/i.test(word)) return isLabel(before) && !AFTER_I.test(after);
  if (/^a$/i.test(word)) return (word === "A" && ((mixedCase && before !== "") || isLabel(before))) || /^(?:hepatitis|vitamin|part|type|influenza|title)$/i.test(before);
  if (/^grants?$/i.test(word)) return /^(?:land|sea|space|block)$/i.test(before);
  if (/^opportunit/i.test(word)) return /^zones?$/i.test(after) || /^(?:equal|economic|educational|employment)$/i.test(before);
  return false;
}

/** Whether each of `words` ("" for a phrase or a compound) is one the search does not require. */
function fillers(words: string[], listing: boolean[], numbered: boolean[], mixedCase: boolean, question: boolean): boolean[] {
  const small = (word: string) => FILLER.has(word.toLowerCase()) || (ASKING.has(word.toLowerCase()) && !(mixedCase && NAMES.test(word)));
  const request = question || asksFor(words);
  const asking = (word: string) => word !== "" && (small(word) || (REQUEST.has(word.toLowerCase()) && !(mixedCase && NAMES.test(word))));
  const out: boolean[] = [];
  // From the end, since a word can depend on what follows: "current federal grants".
  for (let i = words.length - 1; i >= 0; i--) {
    const [word, before, after] = [words[i], words[i - 1] ?? "", words[i + 1] ?? ""];
    const last = i === words.length - 1;
    if (!word) out[i] = false;
    else if (small(word)) out[i] = !meaningful(word, before, after, mixedCase);
    else if (LISTING_WORD.test(word) && !last && (listing[i + 1] || (out[i + 1] && LISTING_WORD.test(after)))) out[i] = true;
    else if (NUMBER_WORD.test(word) && !last && (numbered[i + 1] || (out[i + 1] && NUMBER_WORD.test(after)))) out[i] = true;
    else if (WHICH_GRANTS.test(word) && out[i + 1] && (GRANT_WORD.test(after) || WHICH_GRANTS.test(after))) out[i] = true;
    else if (/^(?:search|searching|look|looking)$/i.test(word)) out[i] = /^for$/i.test(after);
    else if (canApply(words, i)) out[i] = true;
    else if (STATUS_WORD.test(word) && (GRANT_WORD.test(before) || (words.slice(0, i).every(asking) && words.slice(i + 1).some(next => GRANT_WORD.test(next)) && !(/^open$/i.test(word) && OPEN_SUBJECT.test(after))))) out[i] = true;
    else if (/^now$/i.test(word) && STATUS_WORD.test(before)) out[i] = true;
    else if (request && /^(?:open|upcoming|current)$/i.test(word)) out[i] = last || small(after);
    else if (request && word === "us") out[i] = /^(?:show|give|tell|help)$/i.test(before);
    else out[i] = request && REQUEST.has(word.toLowerCase()) && !(mixedCase && NAMES.test(word));
  }
  return out;
}

/** Parts of a slashed term that is one name, or null: "AI/AN", "HIV/AIDS", "K/T", "9/11". Short parts mean nothing apart
 * ("an" is a filler word); "cancer/lung" and "NIH/NSF" are two words. */
function slashed(text: string): string[] | null {
  const parts = text.split("/");
  if (parts.length < 2 || !parts.every(part => /^[\p{L}\p{N}]{1,4}$/u.test(part)) || parts.some(part => /^(?:and|or|not)$/i.test(part))) return null;
  if (parts.every(part => /^\p{N}+$/u.test(part)) || /^hiv\/aids$/i.test(text)) return parts;
  // "STEM/AI" is two words as well.
  if (parts.every(part => /^\p{L}{2,}$/u.test(part) && !FILLER.has(part.toLowerCase())) && parts.some(part => part.length > 3)) return null;
  return parts.some(part => part.length < 3) && !parts.every(part => FILLER.has(part.toLowerCase())) ? parts : null;
}

const FIELD = /^(title|description|synopsis|summary|number|opportunity(?:_?number|_?title)?|agency(?:_?name)?|cfda|aln|keywords?|text|status|category|eligibility|instrument|type):/i;
const DASH = "-\u2212\u2013";
/** Dashes that leave a word out when they stand right before it, however many: "-word", "--word", "\u2014word". */
const MINUS = `${DASH}\u2014\u2015`;
const LEADING_DASHES = new RegExp(`^[${MINUS}]+`);
const HYPHENATED = new RegExp(`^[\\p{L}\\p{N}\\p{M}]+(?:[${DASH}\u2010\u2011][\\p{L}\\p{N}\\p{M}]+)+$`, "u");
// A quoted phrase or an opening parenthesis (with a minus before it or not), a closing one or a bar, or a run of anything else up to a space or a separator.
const TOKEN = new RegExp(`([${MINUS}]*)["\u201c\u201d]([^"\u201c\u201d]*)["\u201c\u201d](\\*?)|([${MINUS}]*\\(|[)|])|([^\\s"\u201c\u201d()|/\\\\,;+=<>\\[\\]{}]+)`, "g");

const SYMBOLS_IGNORED = "*, ?, ^ and ~ were ignored inside or before a word in keywords; only a * at the end of a word works, for every word that starts that way.";

const SYMBOLS_IGNORED_AFTER = "?, ^ and ~ were ignored after a word in keywords; only a * at the end of a word works, for every word that starts that way.";

/** Stands for the slash of a term slashed() keeps whole. */
const SLASH = "\u0001";
/** Stand for the plus of "C++" and the parentheses of "8(a)", which part words elsewhere. In attachments only. */
const [PLUS, OPENS, CLOSES] = ["\u0003", "\u0004", "\u0005"];
const STUCK_PLUS = /(?<=[\p{L}\p{N}\p{M}]\+*)\+(?=\+*(?:[^\p{L}\p{N}+]|$))/gu;
/** "8(a)", "200.414(f)", "10(b)(1)", not "3 (three)". */
const PARAGRAPH = /(?<![\p{L}\p{N}.,$])\d+(?:\.\d+)*(?:\([\p{L}\p{N}]{1,4}\))+(?![\p{L}\p{N}])/gu;
const SLASHED = /(?<![\p{L}\p{N}\p{M}/&]|[\p{L}\p{N}][-\u2010\u2011\u2013])[\p{L}\p{N}]+(?:\/[\p{L}\p{N}]+)+(?![\p{L}\p{N}\p{M}/&*]|[-\u2010\u2011\u2013][\p{L}\p{N}])/gu;
/** NOT in a sentence, as Grants.gov titles have it: "THIS IS NOT A REQUEST FOR APPLICATIONS", "Clinical Trial NOT Allowed", "DO NOT APPLY". */
const PLAIN_NOT = /(?<![\p{L}\p{N}])(?:NOT (?:A REQUEST|ALLOWED|[Aa]llowed)|DO NOT \p{L}+)(?![\p{L}\p{N}])/gu;

/** Two words that are one term, read as if hyphenated. The first group loses its meaning with its filler word: "for profit" is
 * not "profit". Not after "non", nor where "for" belongs to the word before it ("looking for"). */
const KEPT = /(?<![\p{L}\p{N}])(?:(?<!(?<![\p{L}\p{N}])(?:non|look|looking|search|searching) )for profits?|in (?:kind|person)|at risk|on (?:campus|site|line|going)|cost shar(?:e|es|ed|ing))(?![\p{L}\p{N}\p{M}])/giu;

/** "I'm", "we're", "they'd": the first word is what counts. */
const CONTRACTED = /^(i|you|we|they|it|that|there|who|what|how|where)['\u2018\u2019\u02bc](?:m|re|ve|d|ll)$/iu;
/** "don't", "doesn't", "can't": a "not" in a sentence. */
const CONTRACTED_NOT = /^\p{L}+n['\u2018\u2019\u02bc]t$/iu;

/** Without their apostrophe. "Im" only before what follows it in a request. */
const BARE_IM = /(?<![\p{L}\p{N}])[Ii]m(?= (?:a|an|the|in|with|looking|searching|seeking|trying|interested|hoping|applying|working|new)(?![\p{L}\p{N}]))/gu;
const BARE_NOT = /(?<![\p{L}\p{N}])(do|does|did|is|are|ca|wo|could|should|would)nt(?![\p{L}\p{N}])/giu;
/** Text outside double quotes, changed. */
const outside = (text: string, change: (part: string) => string): string => text.replace(/["\u201c\u201d][^"\u201c\u201d]*["\u201c\u201d]|[^"\u201c\u201d]+/g, part => (/^["\u201c\u201d]/.test(part) ? part : change(part)));

/** Two words or more in single quotes: a phrase, as in double ones. Not the apostrophes of "farmers' and ranchers'". */
const SINGLE_QUOTED = /(?<![^\s(\-])['\u2018\u2019](?=[^\s'\u2018\u2019])((?:[^'\u2018\u2019]|(?<=\p{L})['\u2018\u2019](?=\p{L}))*\s(?:[^'\u2018\u2019]|(?<=\p{L})['\u2018\u2019](?=\p{L}))*)(?<=\S)['\u2018\u2019](?![\p{L}\p{N}])/gu;
/** Keywords with those phrases in double quotes, and the phrases. */
export function doubleQuoted(keywords: string): {text: string; phrases: string[]} {
  const phrases: string[] = [];
  return {text: outside(keywords, part => part.replace(SINGLE_QUOTED, (_, phrase: string) => { phrases.push(phrase.trim()); return `"${phrase}"`; })), phrases};
}

/** A search for grants without cost sharing. "No" and "without" are in nearly every text, so they find nothing of the kind. */
const COST = "(?:(?:non[- ]?federal )?(?:cost[- ]?)(?:shar(?:e|es|ing)|match(?:ing)?)|matching (?:funds?|funding|requirements?)|match requirements?)(?![\\p{L}\\p{N}])";
const NO_COST_SHARE = new RegExp(`["\u201c\u201d][^"\u201c\u201d]*["\u201c\u201d]|(?<![\\p{L}\\p{N}-])(no|without)(?: (?:a|any|required|mandatory))* (?=["\u201c]?${COST})`, "giu");
const COST_WORDS = new RegExp(`(?<![\\p{L}\\p{N}-])${COST}`, "iu");

/** Other ways to write an opportunity number: "PAR25-243" is "PAR-25-243". */
const numberSpelling = (parts: string[]): string[] => {
  const match = parts.length === 2 && /^\d{3,4}$/.test(parts[1]) ? parts[0].match(/^(\p{L}{2,4})(\d{2})$/u) : null;
  return match ? [`${match[1]} ${match[2]} ${parts[1]}`] : [];
};
/** A term with symbols that do nothing inside it taken out: "cancer^2" is "cancer", as are "can*cer" and "can?cer". In
 * "Haiti?s" and "Program?Improving" the mark stands for an apostrophe or a dash the file lost, which parts two words. */
const plainSymbols = (text: string): string => text.replace(/(?<=\p{L})[\^~]\d+(?:\.\d+)?(?![\p{L}\p{N}])/gu, "").replace(/(?<=\p{L})(?!\?(?:s|t|d|m|re|ve|ll)(?!\p{L}))[*?^~]+(?=\p{L})/giu,
  (mark, at: number, whole: string) => (mark === "?" && /^\p{Ll}\?\p{Lu}/u.test(whole.slice(at - 1)) ? mark : ""));

/** "10%" finds what "10" does, since the index has no "%"; with "10 percent" as another way to write it, texts that have that rank first. */
const PERCENT_SIGN = /\d%[^\p{L}\p{N}]*$/u;
const asPercent = (parts: string[]): string => `${parts.join(" ")} percent`;

const AMOUNT = "\\d(?:[\\d,.]*\\d)?";
/** A word with an "&" stuck to one side of it: "&health", "health&". */
const AMP_WORD = "[\\p{L}\\p{N}](?:[\\p{L}\\p{N}\\p{M}'\u2019.-]*[\\p{L}\\p{N}\\p{M}])?";
/** A symbol that changes what is meant: "$500", ">50", "10%", "65+", "C++", "C#", "@home", "nih@", "#STEM", "#100", "&health". Not the "&" of "R&D", whose
 * parts are looked for side by side, nor that of "health & safety", nor the "#" of "CFDA #84.215" or "FOA# PAR-25-243". */
const SYMBOL = new RegExp(`(?<![^\\s("\u201c\u201d])&+(${AMP_WORD})(?![\\p{L}\\p{N}\\p{M}&])|(?<![${MINUS}\\p{L}\\p{N}\\p{M}&'\u2019._/])(${AMP_WORD})&+(?![^\\s)"\u201c\u201d])`
  + `|(?<![\\p{L}\\p{N}])((?:[<>\u2264\u2265]=? ?)?[$\u20ac\u00a3\u00a5] ?|[<>\u2264\u2265]=? ?)?(${AMOUNT})(\\p{L}*)( ?%(?![\\p{L}\\p{N}])|\\+(?![\\p{L}\\p{N}]))?`
  + "|(?<![\\p{L}\\p{N}])(\\p{L}[\\p{L}\\p{N}]*)(?:\\+{2,}|\\+(?![\\p{L}\\p{N}])|(?<=(?<![\\p{L}\\p{N}])\\p{L}{1,2})#(?![\\p{L}\\p{N}]))"
  + "|(?<![^\\s(])[@#](\\p{L}+)(?![\\p{L}\\p{N}-]*\\d)|(?<![^\\s(])#(\\d+)(?![\\p{L}\\p{N}]|[-.,]\\d|-\\p{L})|(?<![\\p{L}\\p{N}._-])(\\p{L}[\\p{L}\\p{N}]*)@(?![\\p{L}\\p{N}])", "gu");

/** The words and numbers typed with such a symbol, and what is looked for in their place. */
function droppedSymbols(keywords: string): {typed: string; as: string[]}[] {
  const found = new Map<string, string[]>();
  for (const [segment] of keywords.matchAll(/["\u201c\u201d][^"\u201c\u201d]*["\u201c\u201d]|[^"\u201c\u201d]+/g)) {
    // In a longer phrase "10%" is also looked for as "10 percent", beside the same words.
    const phrase = /^["\u201c\u201d]/.test(segment) && segment.slice(1, -1).replace(/(?<=\d) %/g, "%").trim().includes(" ");
    for (const [typed, joined, joining, before, amount, unit, after, word, tag, count, name] of segment.matchAll(SYMBOL)) {
      if (amount === undefined) found.set(typed, [joined ?? joining ?? word ?? tag ?? count ?? name]);
      else if (after?.includes("%") && !unit && !phrase) found.set(typed, [amount, `${amount} percent`]);
      else if (before || after?.startsWith("+")) found.set(typed, [amount + unit]);
    }
  }
  return [...found].map(([typed, as]) => ({typed, as}));
}

/** A dash or "!" that stands before a word and does not leave it out. Not a dash before a number, as in "10 - 20", nor the "!" that ends a sentence. */
const LOOSE_DASH = new RegExp(`(?<![^\\s(])[${MINUS}]+\\s+["(]*\\p{L}`, "u");
const LOOSE_BANG = /(?<![^\s([{&|/\\,;+=-])!+\s*["([]*[\p{L}\p{N}]/u;
/** After a word, where "?" can also end a question. */
const AFTER_WORD = /[\p{L}\p{N}\p{M}][\^~]+(?![\p{L}\p{N}?*^~])/u;
const MARK_AFTER_WORD = /[\p{L}\p{N}\p{M}]\?+(?![\p{L}\p{N}?*^~])/u;
/** Where a symbol is part of an address, or says "number": "FOA# PAR-25-243", "CFDA # 84.215". */
const OWN_SYMBOLS = /https?:\S+|[\p{L}\p{N}._-]+@(?=[\p{L}\p{N}])|(?<=\p{L})#|#(?= ?[\p{L}\p{N}-]*\d)/gu;

/** Symbols that say something and are not looked for in attachments, with what they were typed in. */
function ignoredSymbols(keywords: string): string[] {
  const found: string[] = [];
  for (const [, phrase, typed] of keywords.matchAll(/["\u201c\u201d]([^"\u201c\u201d]*)["\u201c\u201d]|([^\s"\u201c\u201d]+)/g)) {
    const text = (phrase ?? typed).trim();
    // In <word> and [word] they are brackets. One of the others stands for something only where it touches a word.
    const inner = text.replace(/^([^\p{L}\p{N}]*)[<[{](.*)[>\]}]([^\p{L}\p{N}]*)$/su, "$1$2$3");
    const others = [...new Set([...inner.matchAll(/[<>\u2264\u2265=\u20ac\u00a3\u00a5[\]{}]|(?<!\S)[+#%$@]+(?!\S)/g)].flatMap(([symbols]) => [...symbols]))];
    if (others.length) found.push(`${others.join(" ")} was ignored in ${JSON.stringify(text)}: the only symbols matched are +, #, %, $, & and @, and a dot in front of a word.`);
  }
  return [...new Set(found)];
}

/** Notes on the symbols droppedSymbols() does not name. "&", "+" and "/" between words need none, since both words are
 * required, nor do parentheses, which are read as such. `asked`: the keywords are a question. */
function looseSymbols(keywords: string, asked: boolean): string[] {
  const unquoted = keywords.replace(/["\u201c\u201d][^"\u201c\u201d]*["\u201c\u201d]/g, '"x"');
  const left = unquoted.replace(OWN_SYMBOLS, " ").replace(SYMBOL, " ");
  const pairs = [["[]", "[ ]"], ["{}", "{ }"]].flatMap(([pair, shown]) => ([...pair].some(mark => left.includes(mark)) ? [shown] : []));
  const others = [...new Set([...pairs, ...left.match(/[<>\u2264\u2265=@#$\u20ac\u00a3\u00a5%]/g) ?? []])];
  const how = "To leave out a word, put a hyphen directly before it, as in cancer -lung.";
  return [
    ...(LOOSE_DASH.test(unquoted) ? [`A dash with a space after it was ignored in keywords, so the word after it is not left out. ${how}`] : []),
    ...(LOOSE_BANG.test(unquoted) ? [`! before a word was ignored in keywords, so the word is not left out. ${how}`] : []),
    ...(AFTER_WORD.test(keywords) || (!asked && MARK_AFTER_WORD.test(keywords)) ? [SYMBOLS_IGNORED_AFTER] : []),
    ...(others.length ? [`Symbols are not searched, so ${others.length === 1 && !pairs.length ? "this one was" : "these were"} ignored in keywords: ${others.join(" ")}.`] : []),
  ];
}

interface Term {
  parts: string[];
  /** Other ways to write it, as text. */
  others: string[];
  /** As typed, for notes. */
  shown: string;
  quoted: boolean;
  hyphenated: boolean;
  /** One name with a slash in it. */
  slashed: boolean;
  /** Two Roman numerals with a dash: "I-II". */
  range: boolean;
  prefix: boolean;
  excluded: boolean;
  /** Left out by a minus, not by NOT. */
  minus: boolean;
  /** Its place among the words typed, AND and OR counted. */
  at: number;
  /** As typed, with the marks on either side of it. */
  typed: string;
  /** It has marks that are looked for (attachments only): "C++", "8(a)", "$500". */
  marked: boolean;
  /** The number it ends with, as typed, and whether it is a percentage. */
  number: string | null;
  percent: boolean;
}

/** `searched`: what the notes say is searched; every word must be in one attachment, and a word left out leaves out the attachment.
 * `ifNone`: notes for an answer with no matches.
 * `exact`: for attachments, each of the words in `match` with what the index cannot tell (exact.ts), and in `without` the same of those to leave out.
 * `each`: every word or phrase is looked for by itself (one opportunity's attachments); `words` has each one, as typed, and its query, and
 * `without` those to leave out, which the caller does and says.
 * `percents`: the numbers asked for as a percentage, which texts are to be ranked by, since the index has no "%".
 * `stemmed`: the index in use still holds word stems (one built before the index held whole words). */
export function keywordQuery(keywords: string, stemmed = false, searched: "opportunities" | "attachments" = "opportunities", each = false): {match: string; notes: Note[]; ifNone: Note[]; percents: string[]; words: {word: string; match: string}[]; exact: Exact[]; without: {words: string[]; match: string; exact: Exact[]} | null} {
  const inTexts = searched === "attachments";
  const terms: Term[] = [];
  const ignored = new Set<string>();
  const notes: Note[] = [];
  const say = (code: NoteCode, text: string) => { if (!notes.some(made => made === text)) notes.push(note(code, text)); };
  let not = false; // the next term is one to leave out
  let group = 0; // how many parentheses deep inside "-( ... )" or "NOT ( ... )"
  let at = 0;
  const add = (text: string, quoted: boolean, prefix: boolean, minus: boolean, hyphenated = false, percent = quoted && PERCENT_SIGN.test(text) && !/\s\S/.test(text.trim()), raw = text) => {
    at++;
    const parts = wordsOf(text);
    if (!parts[0]) return;
    // "NOT the lung" is about the lung.
    if (not && !quoted && parts.length === 1 && FILLER.has(parts[0].toLowerCase())) return;
    let star = prefix;
    if (star && parts.join("").length < 3) {
      say("keywords_symbol_ignored", `* was ignored after ${JSON.stringify(parts.join(" "))}: it needs at least three letters or digits before it.`);
      star = false;
    }
    const slashed = !quoted && text.includes(SLASH);
    const range = !quoted && RANGE.test(text);
    const spellings = quoted ? phraseSpellings(text) : range ? [] : [otherSpelling(parts, hyphenated) ?? []].flat();
    // "PI/PD" is "PD/PI"; "AN AI" is not "AI/AN".
    if (slashed && parts.length === 2 && parts.every(part => /^\p{L}+$/u.test(part) && !FILLER.has(part.toLowerCase()))) spellings.push(`${parts[1]} ${parts[0]}`);
    // Something in it was read otherwise ("cancer^2"): then as it was read.
    const typed = asTyped(wordsOf(raw).join(" ") === parts.join(" ") ? raw : text, false);
    const marked = inTexts && hasMarks(typed, COMMA);
    const spelled = inTexts ? [...fractionForms(typed), ...(quoted && /^\d+ percent$/i.test(typed.trim()) ? [`${parts[0]}%`] : [])] : [];
    const shown = marked ? asTyped(typed).trim().replace(/^[^\p{L}\p{N}.+#%$&@]+|[^\p{L}\p{N}\p{M}+#%$&@)]+$/gu, "").replace(/\s+/g, " ") : parts.join(" ");
    terms.push({parts, others: [...spellings, ...(marked ? numberForms(typed) : []), ...numberForms(text), ...numberSpelling(parts), ...(percent ? [asPercent(parts)] : []), ...spelled], shown: shown + (star ? "*" : ""), typed, marked, quoted, hyphenated, slashed, range, prefix: star, excluded: minus || not || group > 0, minus: minus && !not && !group, at,
      number: text.replaceAll(COMMA, ",").match(/\d(?:[\d,.]*\d)?(?=\D*$)/)?.[0] ?? null, percent});
    not = false;
  };

  /** Without what stands for other marks; `commas`: those of numbers too. */
  function asTyped(part: string, commas = true): string {
    const marks = part.replaceAll(SLASH, "/").replaceAll(PLUS, "+").replaceAll(OPENS, "(").replaceAll(CLOSES, ")");
    return commas ? marks.replaceAll(COMMA, ",") : marks;
  }
  const typedPhrases = doubleQuoted(keywords);
  if (typedPhrases.phrases.length) say("keywords_read_as", `Words in single quotes were read as a phrase: ${typedPhrases.phrases.map(phrase => JSON.stringify(phrase)).join(", ")}.`);
  let noCost = "";
  const read = outside(typedPhrases.text.replace(/(?<![\p{L}\p{N}])NEAR(?:\/\d+(?![\p{L}\p{N}])|\s*\(([^()]*?),\s*\d+\s*\))/gu, (_, inside?: string) => (inside === undefined ? "NEAR" : `NEAR (${inside})`)),
    part => part.replace(BARE_IM, "I'm").replace(BARE_NOT, "$1n't"))
    // In quotes, "no cost sharing" is a phrase to look for.
    .replace(NO_COST_SHARE, (match, no?: string) => { noCost ||= no?.toLowerCase() ?? ""; return no ? "" : match; })
    .replace(STANDARD_FORM, (_, a, b, c, letter) => `SF-${a ?? b ?? c}${letter}`)
    // Not "a.i.", which is also how a rule numbers its paragraphs: the word "AI" is looked for.
    .replace(/(?<![\p{L}\p{N}.])A\.I(?:\.(?![\p{L}\p{N}])|(?![\p{L}\p{N}.]))/giu, "AI")
    .replace(SLASHED, match => slashed(match)?.join(SLASH) ?? match)
    // "501(c)(3)", "501c(3)" and "501 c 3" are one term, as are "Ph.D." and "Ph D".
    .replace(/(?<![\p{L}\p{N}.])501 ?(?:\(c\)|c) ?(?:\((\d{1,2})\)|(\d{1,2}))(?:'?s)?(?![\p{L}\p{N}])/giu, (_, a, b) => `501c${a ?? b}`)
    .replace(/(?<![\p{L}\p{N}])ph(?:\. ?| )d(?:\.?s)?(?![\p{L}\p{N}])/giu, "PhD")
    .replace(PLAIN_NOT, match => match.toLowerCase().replaceAll(" ", "-"))
    .replace(/(?<!\d)\d{1,3}(?:,\d{3})+(?!\d)/g, number => number.replaceAll(",", COMMA))
    .replace(/(?<=\d)[- ](?:percent|per cent|pct)(?![\p{L}\p{N}])/giu, " percent")
    .replace(/(?<=\d) +%(?![\p{L}\p{N}])/gu, "%")
    // "CFDA#84.215" and "No.84.215".
    .replace(/(?<=\p{L})#(?=[\p{L}\p{N}]*\d)|(?<=(?<![\p{L}\p{N}])(?:no|nos|num))\.(?=[\p{L}\p{N}]*\d)/giu, " ")
    .replace(/(?<![\p{L}\p{N}])not for profits?(?![\p{L}\p{N}])/giu, match => match.replaceAll(" ", "-"))
    .replace(KEPT, match => match.replace(" ", "-"));
  const text = inTexts ? outside(read, part => part.replace(PARAGRAPH, match => match.replaceAll("(", OPENS).replaceAll(")", CLOSES)).replace(STUCK_PLUS, PLUS)) : read;
  // A minus leaves a word out only at the start or after a space: in "(RCORP)-Technical" it is a dash.
  const opens = (index: number) => index === 0 || /[\s(]/.test(text[index - 1]);
  for (const {index, 1: minus, 2: phrase, 3: star, 4: mark, 5: typed} of text.matchAll(TOKEN)) {
    if (phrase !== undefined) {
      const inside = phrase.replace(/[*\s]+$/, "");
      const ending = phrase.slice(inside.length);
      const starred = [...new Set([...inside.matchAll(/([\p{L}\p{N}\p{M}]+)\*+(?=\s)/gu)].map(([, word]) => JSON.stringify(word)))];
      if (starred.length) say("keywords_symbol_ignored", `* was ignored after ${starred.join(", ")}: in double quotes it works only at the end of the last word.`);
      if (/(?<![\p{L}\p{N}\p{M}*])\*|[*?^~](?=[\p{L}\p{N}\p{M}])/u.test(inside)) say("keywords_symbol_ignored", SYMBOLS_IGNORED);
      add(plainSymbols(inside) + ending, true, star !== "" || phrase.trimEnd().endsWith("*"), minus !== "" && opens(index));
      continue;
    }
    if (mark) {
      at++;
      if (mark === "|" && !group) ignored.add("|");
      if (mark.endsWith("(") && (group || not || (mark.length > 1 && opens(index)))) [group, not] = [group + 1, false];
      if (mark === ")" && group) group--;
      continue;
    }
    let word = typed;
    const dashes = word.match(LEADING_DASHES)?.[0] ?? "";
    word = word.slice(dashes.length);
    let excluded = dashes !== "" && opens(index);
    const field = word.match(FIELD);
    if (field) {
      say("keywords_symbol_ignored", `${field[0]} was ignored in keywords: words are looked for in ${searched === "attachments" ? "the text of attachments" : "the title, description, opportunity number, agency name and assistance listing number together"}.`);
      word = word.slice(field[0].length);
      if (!word) {
        not ||= excluded;
        continue;
      }
    }
    if (excluded && /^\p{N}/u.test(word)) {
      say("keywords_symbol_ignored", `${JSON.stringify(asTyped(typed))} was read as ${JSON.stringify(asTyped(word))}, a number to look for; write NOT ${asTyped(word)} to leave it out.`);
      excluded = false;
    }
    for (const piece of word.split(":")) {
      if (/^(?:AND|OR|NOT|NEAR|or|not)$/.test(piece)) {
        // Models often write "a AND b"; every word is already required.
        at++;
        if (piece === "NOT") not = true;
        else if (piece === "not") say("keywords_symbol_ignored", '"not" was left out of the search. To leave out a word, write -word or NOT word.');
        else if (piece !== "AND" && !group) ignored.add(piece.toUpperCase());
        continue;
      }
      // "R&D" is one term; "food&nutrition" is two.
      const joined = /^[^&]{1,3}&[^&]{1,3}$/.test(piece) ? [piece] : piece.split("&");
      for (const part of joined) {
        const bare = part.replace(/^[^\p{L}\p{N}*?^~]+|[^\p{L}\p{N}\p{M}*]+$/gu, "").replace(/['\u2019]s$/iu, "").replace(CONTRACTED, "$1");
        if (CONTRACTED_NOT.test(bare)) {
          at++;
          say("keywords_symbol_ignored", `"${bare.toLowerCase().replace(/.(?=t$)/u, "'")}" was left out of the search. To leave out a word, write -word or NOT word.`);
          continue;
        }
        const inner = bare.replace(/\*+$/, "");
        if (/[*?^~]/.test(inner)) say("keywords_symbol_ignored", SYMBOLS_IGNORED);
        const clean = plainSymbols(inner).replace(/^[*?^~]+/, "");
        add(clean, false, inner !== bare, excluded, HYPHENATED.test(clean) || clean.includes(SLASH), PERCENT_SIGN.test(part), part);
      }
    }
  }
  if (not) say("keywords_symbol_ignored", "NOT was ignored at the end of keywords: no word follows it.");
  if ((text.match(/["\u201c\u201d]/g)?.length ?? 0) % 2) say("keywords_symbol_ignored", "A quotation mark in keywords has no partner, so the words after it were not read as a phrase.");

  // "Invited to Apply -Byrne Grants/Byrne Program": a word asked for as well is not one to leave out.
  const same = (term: Term) => (term.marked ? term.typed.trim() : term.parts.join(" ")).toLowerCase();
  // Nor is a small word: "-The American Center".
  for (const term of terms) {
    if (term.minus && (terms.some(other => !other.excluded && same(other) === same(term)) || (!term.quoted && /^(?:an?|the|of|for|to|in|on|at|by|with|from|and)$/.test(same(term))))) term.excluded = false;
  }

  const wanted = terms.filter(term => !term.excluded);
  const left = terms.filter(term => term.excluded);
  if (!wanted.length) {
    throw new ToolError(left.length ? "keywords only says what to leave out. Add at least one word to look for, e.g. cancer -lung."
      : "keywords has no searchable words. Use words or numbers, e.g. rural health.");
  }
  const mixedCase = /\p{Ll}/u.test(keywords);
  const plain = (term: Term | undefined) => (term && !term.quoted && term.parts.length === 1 ? term.parts[0] : "");
  const listing = wanted.map(({parts}) => parts.length === 2 && /^\d{2}$/.test(parts[0]) && /^\d[\p{L}\p{N}]{2}\p{L}?$/u.test(parts[1]));
  const drop = fillers(wanted.map(plain), listing, wanted.map(isNumber), mixedCase, /\?\s*$/.test(keywords));
  // "15 percent" is "15%", and the index has no "%".
  wanted.forEach((term, i) => { if (/^percent$/i.test(plain(term)) && i && !wanted[i - 1].quoted && wanted[i - 1].at === term.at - 1 && /^\d+$/.test(wanted[i - 1].parts.at(-1)!)) {
    drop[i] = true;
    wanted[i - 1].others.push(asPercent(wanted[i - 1].parts));
    wanted[i - 1].percent = true;
    if (inTexts) Object.assign(wanted[i - 1], {typed: `${wanted[i - 1].typed}%`, marked: true, shown: `${wanted[i - 1].shown} percent`});
  } });
  let kept = wanted.filter((term, i) => term.prefix || !drop[i]);
  // Nothing but such words: the ones that say most are what is asked for, words of a question last.
  for (const says of [(word: string) => ASKED.test(word), (word: string) => GRANT_WORD.test(word), (word: string) => FILLER.has(word.toLowerCase())]) {
    if (!kept.length) kept = wanted.filter(term => says(term.parts[0]));
  }
  if (!kept.length) kept = wanted;
  const small = [...new Set(wanted.filter(term => !kept.includes(term)).map(term => term.shown.toLowerCase()))].filter(word => word !== "and");
  if (small.length) {
    const status = small.some(word => STATUS_WORD.test(word) || word === "current") ? " To search by status, use the statuses setting." : "";
    say("keywords_filler_dropped", `Not required in keywords: ${small.map(word => JSON.stringify(word)).join(", ")}. Such words say little about what an opportunity is for; put a word in double quotes to require it.${status}`);
  }
  const symbols = inTexts ? [] : droppedSymbols(typedPhrases.text).filter(({as}) => !as.some(word => small.includes(word.toLowerCase())));
  if (symbols.length) {
    say("keywords_symbol_ignored", `Symbols beside a word or number are not searched: ${symbols.slice(0, 5).map(({typed, as}) => `${JSON.stringify(typed)} was looked for as ${as.map(word => JSON.stringify(word)).join(" or ")}`).join("; ")}.`
      + (symbols.slice(0, 5).some(({as}) => as.length > 1) ? " The percent sign is not searchable, so any mention of the number matches." : ""));
  }
  const typedWords = typedPhrases.text.match(/[\p{L}\p{N}]+/gu) ?? [];
  const asked = typedWords.some(word => ASKING.has(word.toLowerCase())) || asksFor(typedWords);
  for (const text of [...looseSymbols(typedPhrases.text, asked).filter(text => !inTexts || !text.startsWith("Symbols are not searched")), ...(inTexts ? ignoredSymbols(typedPhrases.text) : [])]) {
    // The note on symbols inside or before a word says the same of those after one.
    if (text !== SYMBOLS_IGNORED_AFTER || !notes.some(made => made === SYMBOLS_IGNORED)) say("keywords_symbol_ignored", text);
  }
  // "Which grants don't require cost sharing" asks the same.
  if (noCost || (COST_WORDS.test(text) && notes.some(made => /^"(?:not|\p{L}+n't)" was left out/u.test(made)))) {
    say("keywords_cost_sharing", `${noCost ? `"${noCost}" was left out of the search. ` : ""}Keywords find ${searched === "attachments" ? "attachments" : "opportunities"} that mention cost sharing or matching, required or not. For those that do not require it, set cost_sharing to false in search_grants.`);
  }

  const isIT = (term: Term) => plain(term) === "IT" && !term.prefix;
  /** How IT was read, for an answer with no matches. */
  const technology: string[] = [];
  const words = new Map<string, string>();
  const exact = new Map<string, Exact>();
  /** A term with what the index cannot tell. */
  const exactly = ({parts, others, quoted, hyphenated, prefix, typed, shown, percent}: Term, related = !quoted): Exact => {
    const forms = (text: string, first: boolean) => alternatives(wordsOf(text), [], prefix, stemmed, {related: related && first, heads: quoted || hyphenated});
    const last = parts.at(-1)!;
    return exactTerm({word: shown, quoted, comma: COMMA, percent, name: /^\p{Lu}{3,}$/u.test(last) && (mixedCase || last.length < 6) ? last : null,
      ways: [{text: typed, forms: forms(typed, true)}, ...others.map(text => ({text, forms: forms(text, false), split: parts.length === 1 && wordsOf(text).length === 2 && wordsOf(text).join("") === parts[0]}))]});
  };
  const query = (list: Term[]): string[] => {
    const out: string[] = [];
    const name = (word: string, term = plainTerm(word, false, [out.at(-1)!])) => {
      if (inTexts && !words.has(word)) exact.set(word, {...term, word});
      if (!words.has(word)) words.set(word, out.at(-1)!);
    };
    for (let i = 0; i < list.length; i++) {
      const {parts, others, quoted, hyphenated, prefix} = list[i];
      const next = list[i + 1];
      // "Phase I" and "Phase I/II": the word and its numeral side by side.
      if (next && !next.quoted && !next.prefix && !next.marked && next.at === list[i].at + 1 && isLabel(plain(list[i])) && next.parts.every(part => isNumeral(parts[0], part))
        && (next.parts.length === 1 || next.slashed || next.range) && !(/^k$/i.test(plain(next)) && plain(list[i + 2]) === "12")) {
        const beside = (numerals: string[]) => anyOf([...pluralForms(parts[0]).flatMap(label => numerals.map(numeral => `"${label} ${numeral}"`)),
          ...(LONG_NUMERAL.test(`${parts[0]} ${next.parts[0]}`) ? otherSections(parts[0], next.parts[0]) : [])]);
        const numbered = next.parts.map(numerals);
        out.push(numbered.length > 1 ? `(${beside([next.parts.join(" ")])} OR (${numbered.map(beside).join(" AND ")}))` : beside(numbered[0]));
        name(`${list[i].shown} ${next.shown}`);
        i++;
        continue;
      }
      // "health IT": beside a neighbor, since "it" alone is in every text.
      if (isIT(list[i])) {
        const beside = [list[i - 1], next].flatMap((near, side) => (near && plain(near) && !near.prefix && Math.abs(near.at - list[i].at) === 1
          ? [...pluralForms(plain(near)), ...near.others].flatMap(form => ["IT", "information technology"].map(it => (side ? `"${it} ${form}"` : `"${form} ${it}"`))) : []));
        if (beside.length) {
          const [near, side] = plain(list[i - 1]) && beside[0].endsWith('IT"') ? [plain(list[i - 1]), 0] : [plain(next), 1];
          technology.push(...["IT", "information technology"].map(it => JSON.stringify(side ? `${it} ${near}` : `${near} ${it}`)));
          out.push(anyOf(beside));
          name(side ? `IT ${near}` : `${near} IT`);
          continue;
        }
      }
      const forms = alternatives(parts, others, prefix, stemmed, {related: !quoted, heads: quoted || hyphenated});
      const own = anyOf(forms);
      // Two words side by side that are one compound: "health care" also finds "healthcare".
      const [first, second] = [plain(list[i]), plain(next)];
      const pair = first && second && !prefix && !list[i].marked && !next.marked && wanted.indexOf(next) === wanted.indexOf(list[i]) + 1 ? (first + second).toLowerCase() : "";
      if (pair && (/^\p{L}\p{N}{2,}$/u.test(pair) ? !/^[ai]$/i.test(first) : apart(pair)?.startsWith(`${first.toLowerCase()} `))) {
        if (each) {
          // Each of the two by itself, and the compound for both.
          const compound = alternatives([pair], [], next.prefix, stemmed);
          out.push(anyOf([...new Set([...forms, ...compound])]));
          name(list[i].shown);
          out.push(anyOf([...new Set([...alternatives(next.parts, [], next.prefix, stemmed, {related: true}), ...compound])]));
          name(next.shown);
          i++;
          continue;
        }
        i++;
        const both = `${own} AND ${anyOf(alternatives(next.parts, [], next.prefix, stemmed, {related: true}))}`;
        out.push(`((${both}) OR ${alternatives([pair], [], next.prefix, stemmed).join(" OR ")})`);
        if (inTexts) exact.set(`${first} + ${second}`, plainTerm(`${first} ${second}`, false, [out.at(-1)!]));
      } else {
        out.push(own);
        name(list[i].shown, inTexts ? exactly(list[i]) : undefined);
      }
    }
    return [...new Set(out)];
  };
  let match = query(kept).join(" AND ");
  let without: {words: string[]; match: string; exact: Exact[]} | null = null;
  if (left.length) {
    // One NOT over all of them: a chain of NOTs nests, and FTS5 limits the depth.
    const terms = left.flatMap(term => alternatives(term.parts, term.others, term.prefix, stemmed, {heads: term.quoted || term.hyphenated}));
    const leftOut = anyOf([...new Set(terms)]);
    match = `(${match}) NOT ${leftOut}`;
    without = {words: [...new Set(left.map(term => term.shown))], match: leftOut, exact: inTexts ? left.map(term => exactly(term, false)) : []};
    if (!each) say("keywords_exclusion", `${searched === "attachments" ? "Attachments" : "Opportunities"} that mention ${without.words.map(word => JSON.stringify(word)).join(" or ")} were left out${stemmed ? ", with those that hold a word of the same root" : ""}.${searched === "attachments" ? " Another attachment of the same opportunity may still mention it." : ""}`);
  }
  // Looked for one by one, alternatives need no OR.
  if (ignored.size && !each) {
    notes.unshift(note("keywords_or_ignored", `${[...ignored].join(" and ")} ${ignored.size === 1 ? "was" : "were"} ignored in keywords: every word must match. Run separate searches for alternatives.`));
  }
  const ifNone = kept.length > 1 && !each ? [note("keywords_none_matched", `Nothing matched: every word in keywords is required${searched === "attachments" ? ", all in one attachment" : ""}. Try fewer words.`)] : [];
  if (technology.length) ifNone.push(note("keywords_read_as", `IT in keywords was read as information technology and looked for right beside its neighbor: ${technology.join(" or ")}.`));
  return {match, notes, ifNone, percents: [...new Set(kept.flatMap(({percent, number}) => (percent && number ? [number] : [])))],
    words: [...words].map(([word, match]) => ({word, match})), exact: [...exact.values()], without};
}
