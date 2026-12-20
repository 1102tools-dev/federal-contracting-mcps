// _labeled_date and _normalize_date from the Python package (acquisition_gov_mcp/_pdf.py),
// for the pass-through's page parsing (src/live.ts): the dates a part page or
// an index card states, read with the package's own patterns.
import {WORD, escapeRegex} from "./text.ts";
import {casefold} from "./casefold.ts";

// Python's \s in a str pattern.
const S = "[\\t\\n\\v\\f\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]";
// Python's ^ under re.M: the start of the text or just after "\n".
const LINE = "(?<![^\\n])";
const DIGIT = "\\p{Nd}";

const MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"];
const DAYS = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];

// strptime's pieces: %d, %m, %Y, %B and %b (C locale, case-insensitive); a space is \s+.
const D = "(3[01]|[12][0-9]|0[1-9]|[1-9]| [1-9])";
const M = "(1[0-2]|0[1-9]|[1-9])";
const Y = "([0-9]{4})";
const FULL = `(${MONTHS.join("|")})`;
const ABBR = `(${MONTHS.map(m => m.slice(0, 3)).join("|")})`;
const SP = `${S}+`;
// (pattern, which groups are year, month, day), in the package's order.
const FORMATS: [RegExp, (m: RegExpExecArray) => [string, string, string]][] = [
  [new RegExp(`^${FULL}${SP}${D},${SP}${Y}$`, "iu"), m => [m[3], m[1], m[2]]],
  [new RegExp(`^${ABBR}${SP}${D},${SP}${Y}$`, "iu"), m => [m[3], m[1], m[2]]],
  [new RegExp(`^${M}/${D}/${Y}$`, "iu"), m => [m[3], m[1], m[2]]],
  [new RegExp(`^${Y}-${M}-${D}$`, "iu"), m => [m[1], m[2], m[3]]],
  [new RegExp(`^${D}${SP}${FULL}${SP}${Y}$`, "iu"), m => [m[3], m[2], m[1]]],
  [new RegExp(`^${D}${SP}${ABBR}${SP}${Y}$`, "iu"), m => [m[3], m[2], m[1]]],
  [new RegExp(`^${FULL}${SP}${D}${SP}${Y}$`, "iu"), m => [m[3], m[1], m[2]]],
  [new RegExp(`^${ABBR}${SP}${D}${SP}${Y}$`, "iu"), m => [m[3], m[1], m[2]]],
];

function monthNumber(text: string): number {
  if (/^[0-9]+$/.test(text)) return Number(text);
  const name = text.toLowerCase();
  return MONTHS.findIndex(m => m === name || m.slice(0, 3) === name) + 1;
}

const WS_RUN = new RegExp(`${S}+`, "gu");

/** _normalize_date: the date as YYYY-MM-DD, or null. */
export function normalizeDate(raw: string | null | undefined): string | null {
  if (!raw) return null;
  let text = raw.replace(/\xa0/g, " ").replace(WS_RUN, " ").trim().replace(/^[ .]+|[ .]+$/g, "");
  if (text) text = text.replace(new RegExp(`(?<![${WORD}])Sept(?![${WORD}])`, "giu"), "Sep").replace(/\./g, "");
  for (const [pattern, pick] of FORMATS) {
    const m = pattern.exec(text);
    if (!m) continue;
    const [year, month, day] = pick(m).map(s => s.trim());
    const y = Number(year), mo = monthNumber(month), d = Number(day);
    const leap = y % 4 === 0 && (y % 100 !== 0 || y % 400 === 0);
    if (y < 1 || mo < 1 || mo > 12 || d < 1 || d > (mo === 2 && !leap ? 28 : DAYS[mo - 1])) continue;
    return `${String(y).padStart(4, "0")}-${String(mo).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
  }
  return null;
}

const DATE_TEXT = `([A-Z][a-z]+\\.?${S}+${DIGIT}{1,2},?${S}+${DIGIT}{4}|${DIGIT}{1,2}${S}+[A-Z][a-z]+\\.?${S}+${DIGIT}{4}`
  + `|${DIGIT}{1,2}/${DIGIT}{1,2}/${DIGIT}{4}|${DIGIT}{4}-${DIGIT}{2}-${DIGIT}{2})`;
const LINE_START_LABELS = new Set(["date", "issued"]);
const patterns = new Map<string, RegExp>();

function labelPattern(label: string): RegExp {
  let pattern = patterns.get(label);
  if (pattern) return pattern;
  const name = escapeRegex(label);
  const folded = casefold(label);
  // \b before a label (every label starts with a word character); "^\s*" for line-start labels.
  let prefix = LINE_START_LABELS.has(folded) ? `${LINE}${S}*` : `(?<![${WORD}])`;
  prefix +=`${name}(?:${S}+date)?(?:${S}*[:\\-]${S}*|${S}+on${S}+)`;
  if (folded === "effective") prefix = `${LINE}[ \\t]*(?:${DIGIT}+[.)]${S}*)?${name}(?:${S}+date)?(?:${S}*[:\\-]${S}*|${S}+on${S}+|${S}+)`;
  pattern = new RegExp(prefix + DATE_TEXT, "iu");
  patterns.set(label, pattern);
  return pattern;
}

/** _labeled_date: the first date the text states after this label, normalized, or null. */
export function labeledDate(text: string, label: string): string | null {
  const m = labelPattern(label).exec(text);
  return m ? normalizeDate(m[1]) : null;
}
