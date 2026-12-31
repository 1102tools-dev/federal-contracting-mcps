// What the word index cannot tell. To it C++ is "c", 8(a) an 8 before an a, and 500,000 two words that are also in 1,500,000; the
// marks and notes the reader puts in a text ("--- Page 9 ---") are words of the file; and a phrase that goes over a page's end is
// not a phrase. So a term has ways to be written that the index is sure of, and others for which it only names the files that could
// have it: those are read (attachments.ts) and looked through with the patterns made here.

/** One way to write a term: what the index is asked, and the pattern that has to be in the text. */
export interface Way {
  match: string;
  find: RegExp;
  /** The text as it is stored shows whether it can be there. */
  quick: boolean;
  /** For a phrase that goes over a page's end; `match` finds it near one. */
  over: boolean;
}
/** A word or phrase looked for. */
export interface Exact {
  /** As the answer names it. */
  word: string;
  quoted: boolean;
  /** FTS5 queries: a file any of these finds has the term. */
  sure: string[];
  /** Those a file has the term by only if its text says so. */
  maybe: Way[];
  /** Patterns for `sure`. */
  finds: RegExp[];
  /** One of its words is also one of the reader's own, so in a file with such notes `sure` is not. */
  noted: boolean;
}

const NO_WORD = "[^\\p{L}\\p{N}\\p{M}]";
const START = "(?<![\\p{L}\\p{N}\\p{M}])";
const END = "(?![\\p{L}\\p{N}\\p{M}])";
const HYPHEN = "[-\\u00ad\\u2010-\\u2015\\u2212]";

// ---------- a text without the reader's own words ----------

/** Stands for a page's marker in a text that plainText has gone through. */
const PAGE_END = "\u001d";
/** What the reader writes in a text besides page markers and the headings of sheets and files (attachment_reader.py). */
const READER_NOTES = new RegExp("\\[(?:This page was read from an image\\.|Struck-out wording on this page was left out|This file is a marked-up copy\\. Struck-out"
  + "|An equation here was not read|This sheet is hidden in the file|This form has checkboxes\\. This text lists|Old Word format \\(\\.doc\\):|Unreadable text removed: this page's font"
  + "|Blank cells of this sheet are left out|Dynamic \\(XFA\\) form: this page only tells|This page only tells viewers to open)[^\\]\\n]*\\]|\\[This file is too long to be read whole\\. Left out: [^\\n]*", "g");
const NOTE_LINES = new RegExp("^=== (?:Slide \\d+|Notes \\d+|Filled-in values|Form content \\([^\\n]*\\)) ===$|^--- \\[(?:OCR|Unreadable text) [^\\n]*\\] ---$", "gm");
/** A sheet's or file's name is the file's own. */
const HEADING = /^(=== (?:Sheet|File): )(.*)( ===)$/gm;
const PAGE = /^---\s*Page\s+\d+\s*---[ \t]*$/gm;

/** Phrases of which every text with such notes has one, but for headings of sheets and slides, which only "sheet" and "slide" are in. */
export const NOTED_FILES = ['"this page was read from an image"', '"struck out wording"', '"dynamic xfa form"', '"filled in values"', '"sheet"', '"slide"', '"too long to be read whole"', '"open the original on"'].join(" OR ");
/** The notes most files with any have, as words. */
const NOTES = [" this page was read from an image check figures against the original file ", " struck out wording on this page was left out of this text ", " this file is a marked up copy struck out deleted wording was left out of this text if a clean copy is posted too prefer that one ",
  " form content dynamic xfa form layout not kept ", " dynamic xfa form this page only tells viewers to open it in adobe reader the form s text is under form content below ", " filled in values "];
/** Words that are in notes and seldom in a search for anything else, or in a file without them. */
const NOTE_WORDS = new Set("image images figures dynamic xfa layout adobe viewers sheet sheets slide slides content filled".split(" "));
const isNoted = (form: string): boolean => (form.includes(" ") ? NOTES.some(note => note.includes(` ${form} `)) || /^(?:page|slide|notes) \d+$/.test(form) : false);

const accents = new Map<string, string>();
/** A letter without its accent, as the index has it; as long as before. */
const bareLetter = (letter: string): string => {
  let bare = accents.get(letter);
  if (bare === undefined) {
    bare = letter.normalize("NFD")[0];
    accents.set(letter, bare);
  }
  return bare;
};
const unaccented = (text: string): string => text.replace(/[\u00c0-\u024f\u1e00-\u1eff]/g, bareLetter);
const blank = (text: string): string => " ".repeat(text.length);

/** A text to look through: as long, with spaces for what the reader wrote in it. */
export function plainText(text: string): string {
  const plain = unaccented(text.replaceAll(PAGE_END, " ").replace(PAGE, marker => PAGE_END + blank(marker.slice(1))).replace(READER_NOTES, blank));
  // Few files have these, and looking for them line by line takes long.
  return !plain.includes("=== ") && !plain.includes("--- [") ? plain
    : plain.replace(NOTE_LINES, blank).replace(HEADING, (_, before: string, name: string, after: string) => blank(before) + name + blank(after));
}

// ---------- patterns ----------

/** A page's number in a line of its own: "9", "- 9 -", "Page 9 of 20". */
const NUMBER_LINE = `[^\\p{L}\\p{N}\\p{M}\\n]*(?:page\\s?)?(?:\\d{1,4}|[ivxl]{1,6})(?:\\s?(?:of|/)\\s?\\d{1,4})?(?:\\s?\\|\\s?page)?[^\\p{L}\\p{N}\\p{M}\\n]*\\n`;
const BLANK_LINES = "(?:[^\\p{L}\\p{N}\\p{M}\\n]*\\n)*";
/** What can be between two words of a phrase: anything that is no word, or the end of a page with nothing but its number on either side. */
const BETWEEN = `(?:${NO_WORD}+|[^\\p{L}\\p{N}\\p{M}\\n]*\\n${BLANK_LINES}${NUMBER_LINE}${NO_WORD}*${PAGE_END} *\\n(?:${BLANK_LINES}${NUMBER_LINE})?${NO_WORD}*|${NO_WORD}*${PAGE_END} *\\n${BLANK_LINES}${NUMBER_LINE}${NO_WORD}*)`;

/** What has to be before, between and after the words of a term, as patterns; null where the index says enough. */
interface Joints {
  before: string | null;
  between: (string | null)[];
  after: string | null;
}
const WHOLE_BEFORE = "(?<!\\d[.,])";
const WHOLE_AFTER = "(?!,\\d{3}(?!\\d))";

const SIGN_RUN = /[+#%$&@]+/;
/** The signs in what stands before a word. A # before a number only says "number": "CFDA #84.215". */
const signsIn = (gap: string, next = ""): string | undefined => (/^\d/.test(next) ? gap.replace(/#+$/, "") : gap).match(SIGN_RUN)?.[0];
/** Signs as a pattern: as many as typed, so that C+ is not in C++. */
const signs = (run: string): string => [...run.matchAll(/(.)\1*/gu)].map(([same, sign]) => {
  const escaped = "+$".includes(sign) ? `\\${sign}` : sign;
  const all = `${escaped}{${same.length}}`;
  return sign === "&" ? `\\s*${all}\\s*` : sign === "$" ? `${all}\\s?` : sign === "%" ? `\\s?${all}` : `(?<!${escaped})${all}(?!${escaped})`;
}).join("");
const isDigits = (word = "") => /^\d+$/.test(word);
const isLetter = (word = "") => /^\p{L}$/u.test(word);
/** 8 (a) with a space only where it cannot be a number and a remark: "3 (three)". */
const opensCode = (gap: string, last: string, next: string, after: string) => after.startsWith(")") && isDigits(last)
  && (gap === "(" ? next.length < 5 : gap === " (" && last.length < 3 && isLetter(next));

/** `comma`: what stands for the comma of a number in `typed`. `split`: it was typed as one word, "P30". */
function jointsOf(typed: string, comma: string, split: boolean): Joints {
  const words = typed.match(/[\p{L}\p{N}\p{M}]+/gu) ?? [];
  const gaps = typed.split(/[\p{L}\p{N}\p{M}]+/u);
  const between = words.slice(1).map((next, i): string | null => {
    const [last, before, gap, after] = [words[i], gaps[i], gaps[i + 1], gaps[i + 2]];
    if (gap === comma) return ",";
    // Not the 30 of "p. 30".
    if (split) return isLetter(last) ? `${HYPHEN}\\s?` : isLetter(next) ? `(?:${HYPHEN}| )` : null;
    const run = signsIn(gap, next);
    if (run) return `${gap.startsWith(run) ? "" : `${NO_WORD}*?`}${signs(run)}${gap.endsWith(run) ? "" : `${NO_WORD}*`}`;
    if (gap === "/" && [last, next].every(word => /^\d{1,2}$/.test(word)) && !before.endsWith("/") && !after.startsWith("/")) return "\\s?[/\\u2044]\\s?";
    if (opensCode(gap, last, next, after)) return "\\s*\\(\\s*";
    if (gap === ")(") return "\\s*\\)\\s*\\(\\s*";
    // A-10, but not the end of a longer number: FA8652-26-R-0001.
    if (/^[-\u2010-\u2015\u2212]$/.test(gap) && isLetter(last) && /^\d{1,4}\p{L}?$/u.test(next) && /^(?:$|[\s,.;:)"])/.test(after) && /(?:^|[\s("])$/.test(before)) return `(?:${HYPHEN}\\s?|\\s${HYPHEN})`;
    return null;
  });
  // Of the marks at either end only those that touch the word.
  const [first, last] = [gaps[0].match(/\S*$/)![0], gaps.at(-1)!.match(/^\S*/)![0]];
  const [opening, closing] = [signsIn(first, words[0]), last.match(/^[+#%$&@]+/)?.[0]];
  const before = opening ? signs(opening) : /(?:^|[^.])\.$/.test(first) && /^\p{L}/u.test(words[0] ?? "") ? "(?<![\\p{L}\\p{N}\\p{M}.])\\." : null;
  const after = between.at(-1)?.endsWith("\\(\\s*") ? "\\s*\\)" : closing ? signs(closing) : null;
  // The decimals of such a number: $1.5 million, 200.414(f).
  if (before !== null || after !== null || between.some(joint => joint !== null)) {
    between.forEach((joint, i) => { if (joint === null && gaps[i + 1] === "." && isDigits(words[i]) && /^\d/.test(words[i + 1])) between[i] = "\\."; });
  }
  return {before, between, after};
}

/** Whether a term as typed has marks that the index does not know and that are looked for. */
export function hasMarks(typed: string, comma: string): boolean {
  const {before, between, after} = jointsOf(typed, comma, false);
  return before !== null || after !== null || between.some(joint => joint !== null);
}

/** A pattern for some words of the index. `broken`: also where a line's end parts one with a hyphen. */
function pattern(words: string[], joints: Joints | null, {star = false, whole = false, broken = false, capitals = false} = {}): RegExp {
  const letters = (word: string) => (broken && /^\p{L}{5,}$/u.test(word) ? `${word.slice(0, 2)}${[...word.slice(2, -2)].map(letter => `(?:-[ \\t]*\\n)?${letter}`).join("")}(?:-[ \\t]*\\n)?${word.slice(-2)}` : word);
  const body = words.map((word, i) => `${i ? joints?.between[i - 1] ?? BETWEEN : ""}${letters(unaccented(word))}`).join("");
  const start = joints?.before ?? `${START}${whole && /^\d/.test(words[0]) ? WHOLE_BEFORE : ""}`;
  const end = joints?.after ?? (star ? "[\\p{L}\\p{N}\\p{M}]*" : `${END}${whole && /\d$/.test(words.at(-1)!) ? WHOLE_AFTER : ""}`);
  return new RegExp(start + body + end, capitals ? "gu" : "giu");
}

// ---------- terms ----------

/** An FTS5 string as words: '"cost share"*'. */
const STRING = /"([^"]+)"(\*?)/g;
const formsIn = (query: string): {words: string[]; star: boolean}[] => [...query.matchAll(STRING)].map(([, words, star]) => ({words: words.split(" "), star: star !== ""}));

/** A term the index is sure of, made of any query. */
export function plainTerm(word: string, quoted: boolean, sure: string[]): Exact {
  const forms = sure.flatMap(formsIn);
  return {word, quoted, sure, maybe: [], finds: forms.map(({words, star}) => pattern(words, null, {star, broken: true})), noted: forms.some(({words}) => words.length === 1 && NOTE_WORDS.has(words[0].toLowerCase()))};
}

export interface Typed {
  word: string;
  quoted: boolean;
  /** Each way to write it, with its punctuation, and the FTS5 strings made of that. The first is as typed. */
  ways: {text: string; forms: string[]; split?: boolean}[];
  comma: string;
  /** A percentage, whose number is a whole one also when "percent" is written out. */
  percent: boolean;
  /** Its last word is in capitals, and a name rather than one of a sentence in capitals. */
  name: string | null;
}

/** Between the first word of a phrase and its last, for one that goes over a page's end: the marker, a page number on either side and a note. */
const PAGE_WORDS = 24;

/** A term with the ways to write it told apart. */
export function exactTerm({word, quoted, ways, comma, percent, name}: Typed): Exact {
  const sure: string[] = [];
  const maybe: Way[] = [];
  const finds: RegExp[] = [];
  let noted = false;
  const seen = new Set<string>();
  for (const {text, forms, split = false} of ways) {
    const joints = jointsOf(text, comma, split);
    // Several words: they can stand on two pages.
    const over = quoted && /\S\s+\S/.test(text.trim());
    const strict = joints.before !== null || joints.after !== null || joints.between.some(joint => joint !== null);
    for (const form of forms) {
      if (seen.has(form)) continue;
      seen.add(form);
      const [{words, star}] = formsIn(form);
      // Another way to write one of its words can have more or fewer.
      const own = strict && words.length === joints.between.length + 1 ? joints : null;
      const whole = own !== null || percent;
      const last = words.at(-1)!.toLowerCase();
      // "the bias" is no plural of "the BIA".
      if (name !== null && !star && words.length > 1 && last.length > name.length && last.startsWith(name.toLowerCase())) continue;
      const plural = name !== null && !star && words.length === 1 && words[0].length >= name.length && words[0].toLowerCase() !== name.toLowerCase();
      // "BIAs" is the plural of BIA, "bias" another word; and what has no such ending is written in capitals.
      const find = plural ? pattern([words[0].toLowerCase().startsWith(name.toLowerCase()) ? name + words[0].slice(name.length).toLowerCase() : words[0].toUpperCase()], null, {capitals: true})
        : pattern(words, own, {star, whole, broken: own === null});
      if (own || (percent && !star) || plural || isNoted(words.join(" ").toLowerCase())) maybe.push({match: form, find, quick: plural || (own !== null && words.every(each => each.length < 3 || /^\d+$/.test(each))), over: false});
      else {
        sure.push(form);
        finds.push(find);
        noted ||= words.length === 1 && NOTE_WORDS.has(words[0].toLowerCase());
      }
      if (over && words.length > 1) maybe.push({match: `NEAR(${[...new Set(words)].map((each, i, all) => `"${each}"${star && i === all.length - 1 && each === words.at(-1) ? "*" : ""}`).join(" ")} "page", ${PAGE_WORDS + words.length})`, find, quick: false, over: true});
    }
  }
  return {word, quoted, sure, maybe, finds, noted};
}

/** Whether the index is not enough for a term. */
export const isDoubtful = ({maybe, noted}: Exact): boolean => maybe.length > 0 || noted;
/** Whether a text as stored cannot have it, which is quick to see for some terms. `unsure`: the index did not find it in `sure`. */
export const isNotIn = ({sure, maybe}: Exact, text: string, unsure: boolean): boolean => (unsure || !sure.length) && maybe.every(({find, quick}) => quick && text.search(find) < 0);
/** Around a page's end, more than a phrase with PAGE_WORDS between its words takes. */
const PAGE_CHARS = 600;
/** Whether a text (plainText) has it. */
export function isIn({finds, maybe}: Exact, plain: string): boolean {
  if ([...finds, ...maybe.filter(({over}) => !over).map(({find}) => find)].some(find => plain.search(find) >= 0)) return true;
  const over = [...new Set(maybe.filter(({over}) => over).map(({find}) => find))];
  if (!over.length) return false;
  for (let at = plain.indexOf(PAGE_END); at >= 0; at = plain.indexOf(PAGE_END, at + 1)) {
    const near = plain.slice(Math.max(0, at - PAGE_CHARS), at + PAGE_CHARS);
    if (over.some(find => near.search(find) >= 0)) return true;
  }
  return false;
}
/** Where: each place once, in order. */
export function placesOf({finds, maybe}: Exact, plain: string): [number, number][] {
  const all = [...new Set([...finds, ...maybe.map(({find}) => find)])].flatMap(find => [...plain.matchAll(find)].map((found): [number, number] => [found.index, found.index + found[0].length]));
  return apart(all);
}
/** Places that do not overlap: of two that do, the first. */
export function apart(places: [number, number][]): [number, number][] {
  const kept: [number, number][] = [];
  for (const place of places.sort((a, b) => a[0] - b[0] || b[1] - a[1])) if (!kept.length || place[0] >= kept.at(-1)![1]) kept.push(place);
  return kept;
}
