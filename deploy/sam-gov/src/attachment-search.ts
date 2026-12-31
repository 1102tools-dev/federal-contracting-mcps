// Searches of attachment text, in the index the origin server keeps (deploy/origin/sam_attachments_index.py).
// For search_attachments in tools.ts: insideNotice looks in one notice's attachments, insideShared in those of the notices that
// share a solicitation number, and acrossNotices in those of every notice that passes the filters.
// The index has no copy on Cloudflare: while the origin server cannot answer, a search answers {state: "unavailable"}.
import {boxHealth, noticesOriginEnabled} from "./box-first.ts";
import {ToolError, type Database, type Statement} from "./public-types.ts";
import {createRemoteHistoryDb, HistoryOriginError, originUnreachable} from "./remote-sqlite.ts";
import {sameSecondKey} from "./same-second.ts";

type Row = Record<string, any>;
type BoxEnv = Parameters<typeof noticesOriginEnabled>[0];

/** The index's layout this code reads (SCHEMA_VERSION in the job). */
const SCHEMA_VERSION = "1";
/** Longer than any search takes; the origin server gives up a little sooner. */
export const INDEX_TIMEOUT_MS = 7_000;
/** The origin server runs one attachment search at a time; the others wait in line this long. */
const BUSY_WAIT_MS = 6_000;
/** A passage's id is its text's number times this, plus its place in the text. */
const PER_TEXT_BITS = 16;
/** Around each match. Spelled out, since a text can hold any single character. MATCH_OPEN and MATCH_CLOSE in the server. */
export const MARKS = ["[1102tools:<]", "[1102tools:>]"] as const;
const [OPEN_MARK, CLOSE_MARK] = MARKS;
/** In a page's text in the index, between its own words and the first ones of the next page. */
const PAGE_END = "\x1d";

/** What a tool says when a search is "unavailable", worded as Grants.gov's (searchFailed in deploy/grants-gov/src/attachments.ts). */
export const ATTACHMENT_SEARCH_UNAVAILABLE = "Attachment search is unavailable right now. Try again shortly. search_opportunities still works, and get_opportunity still opens a notice's attachments.";

/** What it says when a search across notices takes too long. A filter is no help: pages of every notice are weighed (RANKING). */
export const ATTACHMENT_SEARCH_TOO_LONG = "This search did not finish in time, which can happen when the words are in very many attachments. Search for a phrase in double quotes, or for fewer and less common words. search_opportunities still works.";

/** The index, or undefined when there is none to ask now. */
export function attachmentIndexDb(env: BoxEnv, headers?: Record<string, string>): Database | undefined {
  if (!noticesOriginEnabled(env) || Date.now() < boxHealth.downUntil) return undefined;
  // The notices' own path; the header chooses the index (notices_query in deploy/origin/sam-history/server.py). A server that
  // does not know it yet has no such tables and refuses the query.
  return createRemoteHistoryDb(env.HISTORY_ORIGIN_URL!.trim().replace(/\/+$/, "") + "/notices", env.ORIGIN_SECRET!, {
    timeoutMs: INDEX_TIMEOUT_MS, busyWaitMs: BUSY_WAIT_MS, fetchImpl: env.NOTICES_ORIGIN_FETCH, headers: {...headers, "X-Database": "attachments-index"},
  });
}

// ---------- what is looked for ----------

/** A word or phrase with its symbols, for the origin server to look for in a passage's own text (_Term in
 * deploy/origin/sam-history/server.py): its words, each with its other spellings, and what is before, between and after them. In
 * these a space stands for anything that is no letter or digit; any other character has to be there. */
interface How {
  words: string[][];
  gaps: string[];
  star: boolean;
  /** In place of the gaps, for a short code: "(", ")" and "-" have to be there too, or 8(a) is any 8 before an a. */
  joins?: string[];
  /** The number is a whole one: 675,008.12 is not in 2,675,008.12. */
  number?: true;
  /** A number without commas, not to be found as part of one with them: 250 is not in 250,000 or 1,250. */
  group?: true;
}
export interface Terms {
  /** Each word or phrase as typed, and its FTS5 query. A caller may widen a query with spellings of its own: '("a" OR "b")'.
   * The index knows no symbols: with `symbols`, a passage its query finds has the term only if the server says so. So it is with
   * how.group, but most passages found do have such a number, so fewer are read (NUMBERED). */
  words: {word: string; match: string; quoted: boolean; symbols: boolean; how: How}[];
  /** What to leave out, as typed, one query for all of it without symbols, and what has symbols. */
  without: {words: string[]; match: string | null; symbols: {match: string; how: How}[]; numbers?: {match: string; how: How}[]} | null;
  /** Symbols that are not looked for, with what they were typed in. */
  ignored: {symbols: string; typed: string}[];
}

/** Matched exactly where they touch a word; so is a dot in front of one. Without them C++ is C, and 50% is 50. */
const SYMBOLS = "+#%$&@";
/** What else says something. Other punctuation only parts words, as in 52.212-4 or 24/7 (but see SHORT_CODE). */
const OTHER_SYMBOLS = /[^\P{S}+$`\u00b4\u00a8]|[\u00a7\u00b6\u2030]/gu;

/** 8(a) and A-10. Longer ones (52.212-4, SF-30, FA8652-26-R-0001) say enough by their words, and are also written with spaces. */
const SHORT_CODE = /^[^\p{L}\p{N}]*(?:\d{1,2}\s*(\()\s*\p{L}\s*\)|\p{L}-\d{1,4}\p{L}?)[^\p{L}\p{N}]*$/u;
/** A number with commas. */
const LONG_NUMBER = /(?<!\d)\d{1,3}(?:,\d{3})+(?!\d)/;

/** Whether a word or phrase begins or ends with a number that can be part of one with commas: at its end one to three digits, before a
 * comma or after one, and at its start three. The numbers of 52.212-4, 800-171 or 1/2 are not looked at. */
function hasGroup(raw: string): boolean {
  const typed = raw.split(/\s+/).map(part => part.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "")).filter(Boolean);
  return (/^\d{3}(?:\.\d+)?$/.test(typed[0]) || /^\d{1,3}$/.test(typed.at(-1)!)) && !typed.some(part => /^\d+\/\d+$/.test(part));
}

/** What stands before, between or after words, as How has it. */
function gapOf(typed: string, first: boolean, last: boolean): string {
  let gap = "";
  for (const [i, char] of [...typed].entries()) {
    const dot = char === "." && i === typed.length - 1 && !last && (i ? typed[i - 1] !== "." : first);
    if (SYMBOLS.includes(char) || dot) gap += char;
    else if (!gap.endsWith(" ")) gap += " ";
  }
  // At either end only what touches the word.
  return first ? gap.slice(gap.lastIndexOf(" ") + 1) : last ? gap.split(" ")[0] : gap;
}

/** A word with its plain plural and singular. A form that is no word finds nothing and does no harm; but the plural of a word in
 * capitals can be another word: DOE and does, BIA and bias. */
function endings(word: string): string[] {
  if (!/^\p{L}{3,}$/u.test(word)) return [word];
  if (/.{2}ies$/i.test(word)) return [word, `${word.slice(0, -3)}y`, word.slice(0, -1)];
  if (/.{2}[^sui]s$/i.test(word)) return [word, word.slice(0, -1), ...(/(?:[sxz]|ch|sh)es$/i.test(word) ? [word.slice(0, -2)] : [])];
  if (word === word.toUpperCase()) return [word];
  if (/[^aeiou]y$/i.test(word)) return [word, `${word.slice(0, -1)}ies`];
  return [word, /(?:[sxz]|ch|sh)$/i.test(word) ? `${word}es` : `${word}s`];
}

/** Words and "exact phrases", with a minus or NOT before one to leave out. The index holds whole words as written, without
 * case or accents, so a word finds only itself, or with `plurals` its plural and singular too (for a phrase, those of its last
 * word); one that ends with * finds every word it begins. AND and OR are not looked for. Every term is a quoted string:
 * nothing typed is read as query syntax. A symbol that touches a word (SYMBOLS) has to be there in the text too. */
export function attachmentTerms(keywords: string, {plurals = false} = {}): Terms {
  const words = new Map<string, Omit<Terms["words"][number], "word">>();
  const without = new Map<string, {match: string; symbols: boolean; how: How}>();
  const ignored: Terms["ignored"] = [];
  let not = false;
  for (const [, dash, phrase, typed] of keywords.matchAll(/(?:(?<!\S)([-\u2212\u2013\u2014]+))?["\u201c\u201d]([^"\u201c\u201d]*)["\u201c\u201d]|([^\s"\u201c\u201d]+)/g)) {
    if (typed === "NOT" || typed === "AND" || typed === "OR") {
      not = typed === "NOT";
      continue;
    }
    const minus = phrase === undefined && /^[-\u2212\u2013\u2014]+[.+#%$&@]*\p{L}/u.test(typed);
    const raw = phrase ?? typed;
    const text = raw.replace(/[^\p{L}\p{N}\p{M}]+/gu, " ").trim();
    if (!text) continue;
    const star = /[\p{L}\p{N}\p{M}]{3}\*[^\p{L}\p{N}*]*$/u.test(raw);
    const parts = raw.split(/[\p{L}\p{N}\p{M}]+/u);
    const gaps = parts.map((gap, i) => gapOf(gap, i === 0, i === parts.length - 1));
    const signs = gaps.some(gap => gap.trim());
    const code = signs ? null : raw.match(SHORT_CODE);
    const joins = code ? (code[1] ? ["", "(", ")"] : ["", "-", ""]) : undefined;
    const number = LONG_NUMBER.test(raw);
    const symbols = signs || Boolean(joins) || number;
    const group = !symbols && !star && hasGroup(raw);
    const last = text.match(/\S+$/)![0];
    const forms = plurals && !star && !gaps.at(-1) ? endings(last) : [last];
    const how: How = {words: [...text.split(" ").slice(0, -1).map(word => [word]), forms].map(all => all.map(word => word.normalize("NFC"))), gaps, star, ...(joins ? {joins} : {}), ...(number ? {number} : {}), ...(group ? {group} : {})};
    const match = star ? `"${text}"*` : anyOf(forms.map(form => `"${text.slice(0, -last.length)}${form}"`));
    // Shown as typed, without what surrounds it: 52.212-4, not 52 212 4.
    const word = gaps[0] + raw.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}\p{M}]+$/gu, "").replace(/\s+/g, " ") + (code?.[1] ? ")" : gaps.at(-1)) + (star ? "*" : "");
    // In <word> they are brackets.
    const others = raw.replace(/^([^\p{L}\p{N}]*)<(.*)>([^\p{L}\p{N}]*)$/su, "$1$2$3").match(OTHER_SYMBOLS);
    if (others) ignored.push({symbols: [...new Set(others)].join(""), typed: raw.trim()});
    if (dash || minus || not) without.set(word, {match, symbols, how});
    else words.set(word, {match, quoted: phrase !== undefined, symbols, how});
    not = false;
  }
  if (!words.size) throw new ToolError(without.size ? "keywords only says what to leave out. Add at least one word to look for, e.g. cybersecurity -hardware." : "keywords has no searchable words.");
  const out = [...without.values()], plain = out.filter(({symbols, how}) => !symbols && !how.group).map(({match}) => match);
  const numbers = out.filter(({how}) => how.group).map(({match, how}) => ({match, how}));
  return {words: [...words].map(([word, term]) => ({word, ...term})), ignored,
    without: out.length ? {words: [...without.keys()], match: plain.length ? anyOf(plain) : null, symbols: out.filter(({symbols}) => symbols).map(({match, how}) => ({match, how})), ...(numbers.length ? {numbers} : {})} : null};
}

const anyOf = (matches: string[]): string => (matches.length > 1 ? `(${matches.join(" OR ")})` : matches[0]);
const allOf = (matches: string[]): string => matches.map(match => `(${match})`).join(" AND ");

// ---------- asking ----------

export interface Unavailable {
  state: "unavailable";
  /** For a log line: a category, never request text. */
  reason: string;
}

/** The server does not know text_has yet. */
class OldServer extends Error {}
/** The index was replaced between two questions about it. */
class Changed extends Error {}

async function attempt<T extends object>(db: Database | undefined, ask: (db: Database) => Promise<T>): Promise<({state: "ok"} & T) | Unavailable> {
  if (!db) return {state: "unavailable", reason: "attachment_index_off"};
  for (let tries = 1; ; tries++) {
    try {
      return {state: "ok", ...await ask(db)};
    } catch (error) {
      if (error instanceof Changed && tries < 3) continue;
      if (error instanceof Changed) return {state: "unavailable", reason: "attachment_index_changed"};
      if (!(error instanceof HistoryOriginError)) throw error;
      if (error.status === 400 && error.detail?.includes("no such function: text_has")) throw new OldServer();
      // As for the notices: when the server is not there at all, the next requests do not wait to find out.
      if (originUnreachable(error)) boxHealth.downUntil = Date.now() + 10_000;
      return {state: "unavailable", reason: error.category.replace("history_origin", "attachment_index")};
    }
  }
}

const META = "SELECT key, value FROM meta";
/** When the index last changed. */
function updatedAt(rows: Row[]): string | null {
  const meta = new Map(rows.map(({key, value}) => [key, value]));
  if (meta.get("schema_version") !== SCHEMA_VERSION) throw new HistoryOriginError("history_origin", "The attachment index has another layout.");
  return meta.get("updated_at") ?? null;
}

// ---------- passages ----------

/** The most characters from the first match of a passage to its last, and those shown before and after them, as on Grants.gov. */
const PASSAGE_CHARS = 240;
const [BEFORE, AFTER] = [60, 100];

const tidy = (words: string): string => words.replace(/[\s\u0000-\u001f\u007f]+/g, " ").replace(/[._]{4,}/g, "...").trim();

/** Workbooks and slides: the files whose text has a heading for each sheet or slide. */
const HAS_SECTIONS = /\.(?:xl|pp)\w+$/i;
/** Such a heading in a passage, where spaces stand for all of it but a sheet's name (without_notes in the job). No other line ends in
 * spaces, but for notes of the reader's that are longer; at the end of a passage they are gone. */
const SECTION_HEADING = /^(?: {15,18}$| {11}(?=.*\S).*(?: {4}$|(?![\s\S])))/gm;
const headingsIn = (text: string): number[] => [...text.matchAll(SECTION_HEADING)].map(({index}) => index);
/** The sheet or slide that a place in a passage is on: how many of the passage's headings come before it. */
const sectionAt = (headings: number[] | undefined, place: number): number => headings?.filter(at => at <= place).length ?? 0;

/** Where its words begin and end. */
function sectionOf(text: string, place: number): [number, number] {
  const headings = headingsIn(text), i = sectionAt(headings, place);
  const start = i ? headings[i - 1] : 0;
  return [start + text.slice(start, place).match(/^\s*/)![0].length, start + text.slice(start, headings[i]).trimEnd().length];
}

/** Where some matches are in a text, with some of the text on each side, whole words only, from `first` to `last` at most. */
function around(text: string, from: number, to: number, first = 0, last = text.length): [number, number] {
  let [start, end] = [Math.max(first, from - BEFORE), Math.max(to, Math.min(last, to + AFTER))];
  if (start > first && /\S/.test(text[start - 1])) {
    const gap = text.slice(start, from).search(/\s/);
    start = gap < 0 ? from : start + gap;
  }
  start += text.slice(start, from).match(/^\s*/)![0].length;
  if (end < last && /\S/.test(text[end])) {
    const gap = text.slice(to, end).search(/\s\S*$/);
    end = gap < 0 ? to : to + gap;
  }
  return [start, end];
}

// ---------- inside one notice, or those that share a solicitation number ----------

export interface InsidePassage {
  /** null for a file without page numbers, and for what comes before the first page. */
  page: number | null;
  /** Where the snippet starts, as get_opportunity's attachment_offset counts. */
  match_offset: number;
  /** Where its first match is, counted the same way. */
  found_at: number;
  words: string[];
  snippet: string;
}
export interface InsideFile {
  /** get_opportunity's attachment_index. */
  attachment_index: number;
  filename: string;
  status: string | null;
  chars: number;
  passages_found: number;
  /** Passages not counted there because they show a word to leave out. */
  passages_left_out: number;
  /** How often each word is in the file, passages left out included. */
  matches_by_word: Record<string, number>;
  passages: InsidePassage[];
}
export interface Inside {
  index_updated_at: string | null;
  /** False: the notice has no attachments in the index (none posted, not read yet, or posted before what it covers). */
  indexed: boolean;
  /** Files with passages, in the notice's order. */
  files: InsideFile[];
  passages_total: number;
  passages_shown: number;
  passages_left_out: number;
  /** Different texts looked in; the same file attached twice is one, listed where it comes first. */
  files_searched: number;
  /** Files not searched, since they have no text. */
  without_text: {attachment_index: number; filename: string; status: string | null}[];
  /** attachment_index of the files whose text another one before them has, each with the first that has it: not searched again, and not
   * listed. */
  same_text: {attachment_index: number; as: number}[];
  /** Words that are in none of the files. */
  words_not_found: string[];
}

interface Passage {
  id: number;
  page: number | null;
  at: number;
  from: number;
  to: number;
  words: Set<string>;
}

/** Words and phrases looked for in one call inside one notice: each is a search of its own. */
export const MAX_INSIDE_WORDS = 10;

interface InsideAsked {
  terms: Terms;
  /** The most passages of one file, and of the whole answer. */
  perFile?: number;
  most?: number;
}

/** Every passage with any of the words in one notice's attachments. At most MAX_INSIDE_WORDS words.
 * A minus leaves out passages that show the word, not whole files. `others` are notices not to search: others_with_text are
 * those of them that have text in the index. */
export async function insideNotice(db: Database | undefined, asked: InsideAsked & {noticeId: string; others?: string[]}): Promise<({state: "ok"; others_with_text?: string[]} & Inside) | Unavailable> {
  const notice = asked.noticeId.toLowerCase();
  const others = asked.others ?? [];
  return attempt(db, async db => {
    let withText: string[] = [];
    const looked = await lookInside(db, asked, {sql: "?", params: [notice]}, ([held]) => {
      withText = (held?.results ?? []).map(({notice_id}) => notice_id);
      return [notice];
    }, others.length ? [db.prepare(`SELECT DISTINCT notice_id FROM notice_files WHERE notice_id IN (${others.map(() => "?").join(", ")}) AND text_id IS NOT NULL ORDER BY notice_id`).bind(...others)] : []);
    return {...looked.of(notice), ...(withText.length ? {others_with_text: withText} : {})};
  });
}

export interface InsideShared {
  index_updated_at: string | null;
  /** How many notices have the solicitation number, in the index or not. Earlier versions count only when asked for. */
  sharing: number;
  /** Earlier versions left out that have text in the index which none of the notices searched has. */
  earlier_with_text: number;
  /** The newest of them all. */
  newest: string | null;
  /** Those in the index, newest first, or only the newest of all when none is. `row` has the columns asked for, with archived. */
  notices: {row: Row; inside: Inside}[];
}

/** The same in the attachments of every notice that has a solicitation number, in one search of the index. `forms`: the
 * number's spellings. `columns` are read from `o`, a notice, posted_at among them. With `archivedSince`, also archived notices
 * posted since then: the index has none from before its window. Earlier versions of a notice are left out unless `earlier`; one
 * posted in the same second as the version labeled latest is not called earlier, and its `row` has same_second. */
export async function insideShared(db: Database | undefined, asked: InsideAsked & {forms: string[]; columns: string; archivedSince?: string; earlier?: boolean}): Promise<({state: "ok"} & InsideShared) | Unavailable> {
  const {forms, columns, archivedSince, earlier} = asked;
  const numberOf = (o: string) => `${o}.solicitation_number COLLATE NOCASE IN (${forms.map(() => "?").join(", ")})`;
  const number = numberOf("o");
  // The + keeps SQLite to the index on the number. The archive's has is_latest and posted_at too.
  const latestOf = (table: string, o: string) => `${table === "opportunities" ? "+" : ""}${o}.is_latest`;
  // Compared are only notices posted when some earlier version was: a few of the thousands some numbers have.
  const tables = ["opportunities", ...(archivedSince ? ["archived_opportunities"] : [])];
  const labeled = {sql: `WITH earlier_times(at) AS MATERIALIZED (${tables.map(table => `SELECT e.posted_at FROM ${table} e WHERE ${numberOf("e")} AND ${latestOf(table, "e")} = 0`).join(" UNION ALL ")}), `
    + `labeled(same) AS MATERIALIZED (${tables.map(table => `SELECT ${sameSecondKey("t")} FROM ${table} t WHERE ${numberOf("t")} AND ${latestOf(table, "t")} = 1 AND t.posted_at IN (SELECT at FROM earlier_times)`).join(" UNION ALL ")})`,
    params: [...tables, ...tables].flatMap(() => forms)};
  const tied = `(+o.is_latest = 0 AND coalesce(${sameSecondKey("o")} IN (SELECT same FROM labeled), 0))`;
  const current = `${number}${earlier ? "" : ` AND (+o.is_latest = 1 OR ${tied})`}`;
  const old = `${number} AND o.is_latest IN (0, 1)${earlier ? "" : ` AND (o.is_latest = 1 OR ${tied})`}`;
  // On the day a notice is archived both tables can have it.
  const notActive = "NOT EXISTS (SELECT 1 FROM opportunities a WHERE a.notice_id = o.notice_id)";
  const lists = [
    {from: `opportunities o WHERE ${current}`, params: forms, columns: `${columns}, ${tied} AS same_second, NULL AS archived_on, 0 AS archived`},
    ...(archivedSince ? [{from: `archived_opportunities o WHERE ${old} AND o.posted_at >= ? AND ${notActive}`,
      params: [...forms, archivedSince], columns: `${columns}, ${tied} AS same_second, o.archived_on, 1 AS archived`}] : []),
  ];
  const listed = {sql: lists.map(({from}) => `SELECT o.notice_id FROM ${from}`).join(" UNION ALL "), params: lists.flatMap(({params}) => params)};
  const scope = {sql: `${labeled.sql} ${listed.sql}`, params: [...labeled.params, ...listed.params]};
  const sharing = [`(SELECT count(*) FROM opportunities o WHERE ${current})`, ...(archivedSince ? [`(SELECT count(*) FROM archived_opportunities o WHERE ${old} AND ${notActive})`] : [])];
  // A version whose every text is in what is searched has nothing to add.
  const left = (table: string) => `${table} o WHERE ${number} AND ${latestOf(table, "o")} = 0 AND NOT ${tied} AND EXISTS (SELECT 1 FROM notice_files f WHERE f.notice_id = o.notice_id AND f.text_id IS NOT NULL AND f.text_id NOT IN (SELECT text_id FROM searched))`;
  const earlierWithText = earlier ? [] : [`(SELECT count(*) FROM ${left("opportunities")})`,
    ...(archivedSince ? [`(SELECT count(*) FROM ${left("archived_opportunities")} AND o.posted_at >= ? AND ${notActive})`] : [])];
  return attempt(db, async db => {
    const about = db.prepare(`${labeled.sql}, searched(text_id) AS MATERIALIZED (SELECT text_id FROM notice_files WHERE text_id IS NOT NULL AND notice_id IN (${listed.sql})) `
      + `SELECT *, ${sharing.join(" + ")} AS sharing, ${earlierWithText.join(" + ") || 0} AS earlier_with_text FROM (${lists.map(({from, columns}) =>
        `SELECT ${columns}, EXISTS (SELECT 1 FROM notices x WHERE x.notice_id = o.notice_id) AS held, row_number() OVER (ORDER BY o.posted_at DESC, o.notice_id) AS place FROM ${from}`).join(" UNION ALL ")}) WHERE held OR place = 1`)
      .bind(...scope.params, ...sharing.flatMap(() => forms), ...(earlier ? [] : listed.params), ...listed.params);
    let rows: Row[] = [];
    const looked = await lookInside(db, asked, scope, ([all]) => {
      rows = [...all.results].sort((a, b) => String(b.posted_at ?? "").localeCompare(String(a.posted_at ?? "")) || a.notice_id.localeCompare(b.notice_id));
      return rows.map(({notice_id}) => notice_id);
    }, [about]);
    const held = rows.filter(row => row.held);
    return {
      index_updated_at: looked.updated, sharing: rows[0]?.sharing ?? 0, earlier_with_text: rows[0]?.earlier_with_text ?? 0, newest: rows[0]?.notice_id ?? null,
      notices: (held.length ? held : rows.slice(0, 1)).map(({held: _, place: __, sharing: ___, earlier_with_text: ____, ...row}) => ({row, inside: looked.of(row.notice_id)})),
    };
  });
}

/** Looks in the attachments of the notices `scope` selects. `order` gives those to show, first to last, from the answers to `more`. */
async function lookInside(db: Database, {terms, perFile = 20, most = 60}: InsideAsked, scope: {sql: string; params: unknown[]}, order: (more: {results: Row[]}[]) => string[], more: Statement[] = []): Promise<{updated: string | null; of: (notice: string) => Inside}> {
  if (terms.words.length > MAX_INSIDE_WORDS) throw new RangeError(`at most ${MAX_INSIDE_WORDS} words can be looked for inside notices`);
  // One search for each word, then those for what to leave out: together, but for what has symbols.
  const {match: plain = null} = terms.without ?? {}, signed = [...(terms.without?.symbols ?? []), ...(terms.without?.numbers ?? [])];
  const looks: {match: string; hows?: How[]}[] = [...terms.words.map(({match, symbols, how}) => ({match, ...(symbols || how.group ? {hows: [how]} : {})})),
    ...(plain ? [{match: plain}] : []), ...(signed.length ? [{match: anyOf(signed.map(({match}) => match)), hows: signed.map(({how}) => how)}] : [])];
  const answers = await db.batch!([
    db.prepare(META).bind(),
    db.prepare(`SELECT notice_id FROM notices WHERE notice_id IN (${scope.sql})`).bind(...scope.params),
    db.prepare(`SELECT notice_id, file, filename, status, chars, text_id FROM notice_files WHERE notice_id IN (${scope.sql}) ORDER BY notice_id, file`).bind(...scope.params),
    ...looks.map(({match, hows}) => db.prepare(
      `SELECT p.id, p.page, p.at, ${hows ? "exact_spans(p.packed, ?, p.own)" : `match_spans(highlight(passages_fts, 0, '${OPEN_MARK}', '${CLOSE_MARK}'), p.own)`} AS spans `
      + "FROM passages_fts CROSS JOIN passages p ON p.id = passages_fts.rowid WHERE passages_fts MATCH ? "
      + `AND passages_fts.rowid >> ${PER_TEXT_BITS} IN (SELECT text_id FROM notice_files WHERE notice_id IN (${scope.sql})) ORDER BY passages_fts.rowid`).bind(...(hows ? [JSON.stringify(hows)] : []), match, ...scope.params)),
    ...more,
  ]);
  const [meta, known, listed] = answers;
  const found = answers.slice(3, 3 + looks.length);
  const updated = updatedAt(meta.results);
  const notices = order(answers.slice(3 + looks.length));
  /** Each notice's texts, by the first file that has it. */
  const filesOf = new Map(notices.map((notice): [string, Map<number, Row>] => [notice, new Map()]));
  for (const row of listed.results) {
    const files = filesOf.get(row.notice_id);
    if (row.text_id !== null && files && !files.has(row.text_id)) files.set(row.text_id, row);
  }

  const spansOf = (row: Row): [number, number][] => {
    const flat: number[] = JSON.parse(row.spans);
    return Array.from({length: flat.length / 2}, (_, i) => [flat[2 * i], flat[2 * i + 1]]);
  };
  const parts = new Map<number, {row: Row; spans: {from: number; to: number; word: string}[]}>();
  const counts = new Map<number, Map<string, number>>();
  const textOf = (id: number) => Math.floor(id / 2 ** PER_TEXT_BITS);
  terms.words.forEach(({word}, i) => {
    for (const row of found[i].results) {
      const spans = spansOf(row);
      const text = textOf(row.id);
      if (!counts.has(text)) counts.set(text, new Map());
      counts.get(text)!.set(word, (counts.get(text)!.get(word) ?? 0) + spans.length);
      if (!parts.has(row.id)) parts.set(row.id, {row, spans: []});
      for (const [from, to] of spans) parts.get(row.id)!.spans.push({from, to, word});
    }
  });
  const unwanted = new Map<number, [number, number][]>();
  for (const row of found.slice(terms.words.length).flatMap(({results}) => results)) unwanted.set(row.id, [...(unwanted.get(row.id) ?? []), ...spansOf(row)]);

  // Matches on two sheets or slides are not one passage, as those on two pages are not.
  const sectioned = new Set(listed.results.filter(({text_id, filename}) => text_id !== null && HAS_SECTIONS.test(filename ?? "")).map(({text_id}) => text_id));
  const texts = new Map<number, string>();
  const several = [...parts].filter(([id, {row, spans}]) => row.page === null && sectioned.has(textOf(id)) && spans.length + (unwanted.get(id)?.length ?? 0) > 1).map(([id]) => id);
  if (several.length) {
    // Only those with a heading after other text: a line that begins with the spaces that stand for it.
    const {results} = await db.prepare(`SELECT id, text FROM (SELECT id, unpack(packed) AS text FROM passages WHERE id IN (SELECT value FROM json_each(?))) WHERE instr(text, char(10) || '${" ".repeat(11)}')`).bind(JSON.stringify(several)).all<Row>();
    for (const {id, text} of results) texts.set(id, text);
  }
  const headings = new Map([...texts].map(([id, text]) => [id, headingsIn(text)]));

  const passages = new Map<number, Passage[]>();
  const leftOut = new Map<number, number>();
  for (const [id, {row, spans}] of [...parts].sort(([a], [b]) => a - b)) {
    const text = textOf(id);
    const own: Passage[] = [];
    const section = (place: number) => sectionAt(headings.get(id), place);
    // Matches close together are one passage.
    for (const {from, to, word} of spans.sort((a, b) => a.from - b.from || a.to - b.to)) {
      const last = own.at(-1);
      if (last && to - last.from <= PASSAGE_CHARS && section(from) === section(last.from)) {
        last.to = Math.max(last.to, to);
        last.words.add(word);
      } else own.push({id, page: row.page, at: row.at, from, to, words: new Set([word])});
    }
    const out = unwanted.get(id) ?? [];
    const kept = own.filter(({from, to}) => !out.some(([start, end]) => start >= from - BEFORE && end <= to + AFTER && section(start) === section(from)));
    if (!passages.has(text)) passages.set(text, []);
    passages.get(text)!.push(...kept);
    leftOut.set(text, (leftOut.get(text) ?? 0) + own.length - kept.length);
  }
  // A text that several notices have is shown for each, by passages of its own.
  const own = new Map<Row, Passage[]>();
  const [firsts, copies] = [[], []] as Passage[][][];
  const seen = new Set<number>();
  for (const files of filesOf.values()) {
    for (const [text, row] of files) {
      const its = (passages.get(text) ?? []).map(passage => ({...passage}));
      own.set(row, its);
      if (its.length) (seen.has(text) ? copies : firsts).push(its);
      seen.add(text);
    }
  }
  const chosen = choose(firsts, copies, perFile, most);

  const ids = [...new Set([...chosen].map(({id}) => id))].filter(id => !texts.has(id));
  if (ids.length) {
    const {results} = await db.prepare("SELECT id, unpack(packed) AS text FROM passages WHERE id IN (SELECT value FROM json_each(?))").bind(JSON.stringify(ids)).all<Row>();
    for (const {id, text} of results) texts.set(id, text);
    if (results.length < ids.length) throw new Changed();
  }
  const words = terms.words.map(({word}) => word);
  const held = new Set(known.results.map(({notice_id}) => notice_id));
  return {updated, of: notice => {
    const files = filesOf.get(notice)!;
    const shown: InsideFile[] = [];
    for (const [text, row] of files) {
      const all = own.get(row)!;
      if (!all.length) continue;
      shown.push({
        attachment_index: row.file, filename: row.filename, status: row.status, chars: row.chars,
        passages_found: all.length, passages_left_out: leftOut.get(text) ?? 0,
        matches_by_word: Object.fromEntries(words.map(word => [word, counts.get(text)?.get(word) ?? 0])),
        passages: all.filter(passage => chosen.has(passage)).map(({id, page, at, from, to, words: has}) => {
          // Only a phrase that goes over the page's end shows words of the next one.
          const [both, pageEnd] = [texts.get(id)!, texts.get(id)!.indexOf(PAGE_END)];
          const whole = pageEnd >= 0 && to <= pageEnd ? both.slice(0, pageEnd) : both;
          // Nor does its snippet show another sheet or slide.
          const [first, last] = page === null && sectioned.has(text) ? sectionOf(whole, from) : [0, whole.length];
          const [start, end] = around(whole, from, to, first, last);
          return {page, match_offset: at + start, found_at: at + from, words: words.filter(word => has.has(word)), snippet: `${start > first ? "..." : ""}${tidy(whole.slice(start, end))}${end < last ? "..." : ""}`};
        }),
      });
    }
    return {
      index_updated_at: updated, indexed: held.has(notice), files: shown,
      passages_total: shown.reduce((sum, file) => sum + file.passages_found, 0), passages_shown: shown.reduce((sum, file) => sum + file.passages.length, 0),
      passages_left_out: [...files.keys()].reduce((sum, text) => sum + (leftOut.get(text) ?? 0), 0), files_searched: files.size,
      without_text: listed.results.filter(({notice_id, text_id}) => notice_id === notice && text_id === null).map(({file, filename, status}) => ({attachment_index: file, filename, status})),
      same_text: listed.results.filter(row => row.notice_id === notice && row.text_id !== null && files.get(row.text_id) !== row).map(row => ({attachment_index: row.file, as: files.get(row.text_id)!.file})),
      words_not_found: words.filter(word => ![...files.keys()].some(text => counts.get(text)?.get(word))),
    };
  }};
}

/** Which passages to show: one of each file, then one for each word a file has, then those with the most of the words. A file
 * that another notice before it has too (`copies`) gets its one, and more only where there is room after the others. */
function choose(firsts: Passage[][], copies: Passage[][], perFile: number, most: number): Set<Passage> {
  const chosen = new Set<Passage>();
  const count = new Map<Passage[], number>();
  const take = (file: Passage[], passage: Passage) => {
    const n = count.get(file) ?? 0;
    if (chosen.size >= most || n >= perFile || chosen.has(passage)) return;
    chosen.add(passage);
    count.set(file, n + 1);
  };
  const ranked = (files: Passage[][]) => files.map(file => ({file, passages: [...file].sort((a, b) => b.words.size - a.words.size || a.id - b.id || a.from - b.from)}));
  const groups = [ranked(firsts), ranked(copies)];
  for (const {file, passages} of groups.flat()) take(file, passages[0]);
  for (const best of groups) {
    for (const {file, passages} of best) {
      const missing = new Set(passages.flatMap(({words}) => [...words]));
      for (const passage of passages) if (chosen.has(passage)) for (const word of passage.words) missing.delete(word);
      for (const word of missing) take(file, passages.find(({words}) => words.has(word))!);
    }
    const rest = best.flatMap(({file, passages}, place) => passages.map(passage => ({file, passage, place})));
    rest.sort((a, b) => b.passage.words.size - a.passage.words.size || a.place - b.place);
    for (const {file, passage} of rest) take(file, passage);
  }
  return chosen;
}

// ---------- what the index holds ----------

/** How many notices and files have text to search, and when that last changed. */
export async function attachmentIndexCoverage(db: Database | undefined): Promise<({state: "ok"; notices_with_text: number; files_with_text: number; index_updated_at: string | null}) | Unavailable> {
  return attempt(db, async db => {
    const [meta, {results: [held]}] = await db.batch!([db.prepare(META).bind(),
      db.prepare("SELECT count(DISTINCT notice_id) AS notices, count(*) AS files FROM notice_files WHERE text_id IS NOT NULL").bind()]);
    return {notices_with_text: held.notices, files_with_text: held.files, index_updated_at: updatedAt(meta.results)};
  });
}

// ---------- across notices ----------

/** Conditions on the notice, `o`: where and params of buildQuery (tools.ts), given the arguments of search_opportunities
 * without keywords. For archived notices, with {archivedTable: true}. */
export interface Filters {
  where: string[];
  params: unknown[];
}
export interface AcrossFile {
  attachment_index: number;
  filename: string;
  status: string | null;
  chars: number;
  /** Pages (or parts of a file without pages) that have any of the words. */
  pages_found: number;
  page: number | null;
  match_offset: number | null;
  snippet: string;
}
export interface AcrossNotice {
  notice_id: string;
  /** Found among the archived notices. */
  archived: boolean;
  /** Its files say it in the same words as notices listed before it, as with a standard clause or form, or are the same files.
   * These come last. */
  repeat: boolean;
  /** The words are all in one file but never on one page. */
  apart: boolean;
  /** Other notices, whatever the filters, found with the same words around the match shown first. null: not compared. */
  same_wording: number | null;
  matching_files: number;
  files: AcrossFile[];
  /** attachment_index of the matching files not listed. */
  other_matching_files: number[];
}
export interface Across {
  index_updated_at: string | null;
  /** Notices that match, all pages of results together. */
  total: number;
  repeats: number;
  /** Notices that have the words only on different pages, and too few of them in the title: neither listed nor in total. */
  apart_left_out: number;
  /** "newest": too many pages have the words for a ranking to mean anything, so notices are by posted date. */
  order: "best" | "newest";
  /** With no notices: whether an attachment has the words all the same, of a notice the filters leave out: on one page of it, or only on
   * different ones. "somewhere": not looked at which, for words with symbols. */
  elsewhere: false | "together" | "apart" | "somewhere";
  /** Pages of notices that pass the filters that could have a word with a symbol (CHECKED), and how many of them were read for it. */
  could_have: number;
  checked: number;
  notices: AcrossNotice[];
}

/** Pages with the words beyond which notices are not ranked by them. A word on that many says little, and scoring each
 * page of them takes most of a second. */
export const RANKED_PAGES = 100_000;
/** The most pages read in one search for words with symbols: those of notices that pass the filters, newest first; and those of the
 * others, which only same_wording needs, all or none. Only C++ and the like come near it: the index finds every page with a
 * lone "c", half of all. 170,000 pages take about 1.5 seconds. */
const CHECKED = {passing: 200_000, others: 40_000};
const FILES_SHOWN = 3;
const SNIPPET_WORDS = 32;
const CUT = "[1102tools:cut]";

const text = (id: string) => `${id} >> ${PER_TEXT_BITS}`;

/** The most numbers looked at so in one search across notices, those with the most digits first, and only one of a single digit: nearly every page
 * is read for those, and of 58,000 pages with a 1, all but 0.4% have it by itself. */
const MAX_NUMBERS = 3;
const numbersOf = (terms: Terms) => terms.words.filter(({how}) => how.group);
/** Whether a text has one of some numbers (How's group) not just as part of a longer one, or with `which` -1 all of them on one page: as far as
 * its pages were asked in this request, this one too. (Asked of one page alone, its id with a minus stands for the text.) */
const textHas = (id: string, which: string, hows: string, page: string) => `CASE WHEN text_has(${id}, ${which}, ${hows}, NULL) THEN 1 ELSE text_has(${id}, ${which}, ${hows}, (SELECT p.packed FROM passages p WHERE p.id = ${page})) END`;

/** A statement to run before one that has `truly`, in the same batch: it asks for the numbers in the pages of `texts` (a query for their ids;
 * all, if not given) that have every word. A text's pages are read until one has the number, most often the first. On its own, since a step of
 * this in a long query is copied too often for SQLite (see acrossNotices). With `all`, the query for pages with every word, those are asked first:
 * one that has all numbers settles the others too. */
function askNumbers(terms: Terms, texts?: {sql: string; params: unknown[]}, all?: string): {sql: string; params: unknown[]} {
  const id = text("passages_fts.rowid"), words = wantedSql(terms, texts && ` AND ${id} IN (SELECT t FROM asked)`);
  const list = [numbersOf(terms), terms.without?.numbers ?? []].flatMap((numbers, out) => {
    const hows = JSON.stringify(numbers.map(({how}) => how));
    return [...(all && !out && numbers.length ? [[all, -1, hows]] : []), ...numbers.map(({match}, i) => [match, i, hows])];
  });
  return {
    sql: `WITH ${texts ? `asked(t) AS MATERIALIZED (${texts.sql}), ` : ""}able(t) AS MATERIALIZED (${words.sql})
      SELECT count(passages_fts.rowid) AS found FROM (SELECT value ->> 0 AS match, value ->> 1 AS k, value ->> 2 AS hows FROM json_each(?) LIMIT -1) j CROSS JOIN passages_fts
      WHERE passages_fts MATCH j.match AND ${id} IN (SELECT t FROM able) AND ${textHas(id, "j.k", "j.hows", "passages_fts.rowid")}`,
    params: [...(texts?.params ?? []), ...words.params, JSON.stringify(list)],
  };
}
/** After askNumbers: that a text has every number, and none to leave out. */
function truly(terms: Terms, id: string): {sql: string; params: unknown[]} {
  const all = [numbersOf(terms), terms.without?.numbers ?? []].map(numbers => numbers.map((_, i) => ({i, hows: JSON.stringify(numbers.map(({how}) => how))})));
  return {sql: all.flatMap((some, out) => some.map(({i}) => ` AND ${out ? "NOT " : ""}text_has(${id}, ${i}, ?, NULL)`)).join(""), params: all.flat().map(({hows}) => hows)};
}

/** Whether a passage has every number of a list of `count`. */
const hasNumbers = (id: string, count: number) => `exact_words((SELECT p.packed FROM passages p WHERE p.id = ${id}), ?, '[]') = ${(2 << count) - 2}`;

/** The texts that have every word and none to leave out, but for numbers: they are not looked at here (askNumbers). */
function wantedSql(terms: Terms, within = "", when = ""): {sql: string; params: unknown[]} {
  const has = (match: string) => `passages_fts MATCH ${match}${within}`;
  return {
    sql: `SELECT t FROM (SELECT DISTINCT j.key, ${text("passages_fts.rowid")} AS t FROM json_each(?) j CROSS JOIN passages_fts WHERE ${has("j.value")}${when}) GROUP BY t HAVING count(*) = ${terms.words.length}${terms.without?.match ? ` EXCEPT SELECT ${text("rowid")} FROM passages_fts WHERE ${has("?")}` : ""}`,
    params: [JSON.stringify(terms.words.map(({match}) => match)), ...(terms.without?.match ? [terms.without.match] : [])],
  };
}

/** wantedSql where some words have symbols, as steps of a WITH: `looked` is which pages have which as typed (exact_words in the
 * server), and `wanted` as above. With `table`, the pages looked at come from the index's table of words with symbols: they are few,
 * and for a term of one word (C++) need not be read. An index may not have it for every text yet, and it does not cover every term: then `ready` is not yes, the steps
 * come out empty at once, and the search is made again without `table`. Those pages come from the words without their symbols: all, or with `newest`, a
 * step that dates the texts of notices that pass the filters, as many as CHECKED says. */
function symbolSteps(terms: Terms, table: boolean, {texts, newest, checked = CHECKED}: {texts?: string; newest?: {sql: string; params: unknown[]}; checked?: typeof CHECKED} = {}) {
  const signed = terms.words.filter(({symbols}) => symbols), out = terms.without?.symbols ?? [], less = terms.without?.match;
  const within = texts ? ` AND ${text("passages_fts.rowid")} IN (SELECT t FROM ${texts})` : "";
  const hows = [signed, out].map(all => JSON.stringify(all.map(({how}) => how)));
  // The table's own pages need no other search for the word; the others are of texts that have all the words.
  const bareTerms = table ? {...terms, words: terms.words.filter(({symbols}) => !symbols)} : terms;
  const bare = bareTerms.words.length ? wantedSql(bareTerms, within, table ? ` AND ${READY}` : "") : undefined;
  const lessLater = !bare && less;
  const dated = newest ? ` LEFT JOIN recent r ON r.t = ${text("f.id")}` : "";
  // Read once for all of them, since each step read is copied (see acrossNotices).
  const each = [...signed.map((_, i) => `max(has & ${2 << i}) > 0`), ...(out.length ? ["max(has & 1) = 0"] : [])].join(" AND ");
  return {
    sql: `${table ? "ready(keys) AS MATERIALIZED (SELECT symbol_keys(?, ?))," : ""}${bare ? `bare(t) AS MATERIALIZED (${bare.sql}),` : ""}${newest ? newest.sql : ""}
      candidates(id, known, unread, passes, k, others) AS MATERIALIZED (${newest ? `SELECT f.id, f.known, f.unread, r.t IS NOT NULL, row_number() OVER (ORDER BY r.t IS NULL, r.d DESC, f.id), sum(r.t IS NULL) OVER () FROM` : "SELECT id, known, unread, 1, 1, 0 FROM"}
        (${table ? `SELECT s.passage AS id, sum(DISTINCT CASE WHEN j.value ->> 3 THEN j.value ->> 2 ELSE 0 END) AS known, max(NOT j.value ->> 3) AS unread FROM ready CROSS JOIN json_each(ready.keys) j CROSS JOIN symbol_words s WHERE s.word >= (j.value ->> 0) AND s.word <= (j.value ->> 1)${bare ? ` AND ${text("s.passage")} IN (SELECT t FROM bare)` : ""}${texts ? ` AND ${text("s.passage")} IN (SELECT t FROM ${texts})` : ""} GROUP BY 1`
          : `SELECT rowid AS id, 0 AS known, 1 AS unread FROM passages_fts WHERE passages_fts MATCH ? AND ${text("rowid")} IN (SELECT t FROM bare)`}) f${dated}),
      looked(id, t, has) AS MATERIALIZED (SELECT c.id, ${text("c.id")}, CASE WHEN c.unread THEN exact_words((SELECT p.packed FROM passages p WHERE p.id = c.id), ?, ?) ELSE c.known END FROM candidates c${newest ? " WHERE c.k <= CASE WHEN c.passes THEN ? WHEN c.others <= ? THEN c.k ELSE 0 END" : ""}),
      wanted(t) AS MATERIALIZED (${signed.length ? `SELECT t FROM looked GROUP BY t HAVING ${each}${lessLater ? ` EXCEPT SELECT ${text("rowid")} FROM passages_fts WHERE passages_fts MATCH ?` : ""}` : "SELECT t FROM bare EXCEPT SELECT t FROM looked WHERE has & 1"})`,
    params: [...(table ? hows : []), ...(bare?.params ?? []), ...(newest?.params ?? []), ...(table ? [] : [anyOf([...signed, ...out].map(({match}) => match))]), ...hows,
      ...(newest ? [checked.passing, checked.others] : []), ...(lessLater ? [lessLater] : [])],
  };
}
/** Of the steps above. Asked before the words are searched for, so that next to nothing is read when it is not. */
const READY = "(SELECT keys IS NOT NULL FROM ready)";

/** How notices are ranked. Measured on 50 questions over 11,430 notices (December 2026). */
const RANKING = {
  /** Pages of one text whose wording is compared, best first. */
  perText: 5,
  /** Pages compared in one search. Those of notices that pass the filters come first. */
  compared: 2_000,
  /** Words read around a match to compare it (the most snippet() gives). */
  words: 64,
  /** A wording that this many notices have, or fewer, counts in full; one that n have, by the square root of common / n. */
  common: 5,
  /** Several words: with more than this many others between them, a page's match counts by `far`. */
  near: 20,
  far: 0.5,
  /** A match beside a box that is not ticked, or in a path or an address. */
  aside: 0.3,
  /** Added to a page for the share of its file's pages that have the words. */
  share: 0.6,
  /** Added to a notice for the share of the words in its title, and in its title or description. */
  title: 0.6,
  described: 0.15,
  /** What a notice has in place of a page's score when none of its pages was compared. */
  uncompared: 0.3,
  /** A notice that has the words only on different pages is listed when its title has this share of them. */
  titleForApart: 0.5,
};

/** Words and phrases looked for in one call: each is several searches. */
export const MAX_ACROSS_WORDS = 10;

/** Notices with a file that has every word and phrase (at most MAX_ACROSS_WORDS, as attachmentTerms gives them), one result for
 * each, best first. A minus leaves out files that have the word; another file of the same notice may still match. `active` and
 * `archived` are the filters for the notices SAM.gov lists as active and for those it has archived; leave one out to leave
 * those notices out.
 *
 * A server from before text_has finds a number also as part of a longer one.
 *
 * Contract text is mostly the same clauses over and over, so what tells notices apart is the wording around a match (`wording`
 * in deploy/origin/sam-history/server.py). A wording many notices have weighs less, whatever the filters. Each wording belongs
 * to the best notice that has it: a notice is shown by its best page whose wording is all its own, and one with no such page
 * comes last (repeat). Where pages are not compared, the same goes for whole files. */
export async function acrossNotices(db: Database | undefined, asked: AcrossAsked): Promise<({state: "ok"} & Across) | Unavailable> {
  try {
    return await searchAcross(db, asked);
  } catch (error) {
    if (!(error instanceof OldServer)) throw error;
    const {words, without} = asked.terms;
    const {numbers = [], ...others} = without ?? {words: [], match: null, symbols: []};
    return searchAcross(db, {...asked, terms: {...asked.terms, words: words.map(word => ({...word, how: asWord(word.how)})),
      without: without && {...others, match: numbers.length ? anyOf([...(others.match ? [others.match] : []), ...numbers.map(({match}) => match)]) : others.match}}});
  }
}

const asWord = ({group: _, ...how}: How): How => how;

interface AcrossAsked {terms: Terms; active?: Filters; archived?: Filters; limit: number; offset: number; filesShown?: number; rankedPages?: number; comparedPages?: number; checkedPages?: typeof CHECKED}

async function searchAcross(db: Database | undefined, asked: AcrossAsked): Promise<({state: "ok"} & Across) | Unavailable> {
  const {active, archived, limit, offset, filesShown = FILES_SHOWN, rankedPages = RANKED_PAGES, comparedPages = RANKING.compared, checkedPages = CHECKED} = asked;
  const matches = asked.terms.words.map(({match}) => match);
  if (matches.length > MAX_ACROSS_WORDS) throw new RangeError(`acrossNotices takes at most ${MAX_ACROSS_WORDS} words`);
  // NEAR takes nothing else.
  if (!matches.every(match => /^"[^"]*"\*?$/.test(match))) throw new RangeError("acrossNotices takes words and phrases without other spellings");
  const digits = ({words}: How) => words.join(" ").length;
  const looked = new Set(numbersOf(asked.terms).map(({how}) => how).sort((a, b) => digits(b) - digits(a)).filter((how, i, all) => digits(how) > 1 || !i || digits(all[i - 1]) > 1).slice(0, MAX_NUMBERS));
  const terms = {...asked.terms, words: asked.terms.words.map(word => word.how.group && !looked.has(word.how) ? {...word, how: asWord(word.how)} : word)};
  const R = RANKING;
  // Each look at one page for a word with * goes through every word it begins: thousands of pages are read in one go instead.
  const starred = terms.words.some(({how}) => how.star);
  const pagesOf = (from: string) => starred ? `passages_fts CROSS JOIN ${from} ON p.id = passages_fts.rowid` : `${from} CROSS JOIN passages_fts ON passages_fts.rowid = p.id`;
  const [all, any, several] = [allOf(matches), anyOf(matches), matches.length > 1];
  // Words with symbols are read in the pages, not in the index (exact_rank and exact_snippet in the server). What only leaves out has
  // no part in the ranking.
  const signed = terms.words.some(({symbols}) => symbols);
  const steps = signed || Boolean(terms.without?.symbols.length);
  const hows = JSON.stringify(terms.words.map(({how}) => how));
  // Numbers are searched for in the index, and then read in the pages that are ranked or shown.
  const numbers = numbersOf(terms), numberHows = JSON.stringify(numbers.map(({how}) => how));
  const read = signed || numbers.length > 0;
  // The pages with all of them, for which the other words are searched for in the index.
  const unsigned = terms.words.filter(({symbols}) => !symbols).map(({match}) => match);
  const everyExact = `SELECT id FROM looked WHERE has >= ${2 ** (terms.words.length - unsigned.length + 1) - 2}${unsigned.length ? " AND id IN (SELECT rowid FROM passages_fts WHERE passages_fts MATCH ?)" : ""}`;
  const everyParams = unsigned.length ? [allOf(unsigned)] : [];
  const wanted = wantedSql(terms);
  const lists = [
    ...(active ? [{table: "opportunities", archived: 0, ...active}] : []),
    // On the day a notice is archived both can have it.
    ...(archived ? [{table: "archived_opportunities", archived: 1, params: archived.params,
      where: [...archived.where, ...(active ? ["NOT EXISTS (SELECT 1 FROM opportunities a WHERE a.notice_id = x.notice_id)"] : [])]}] : []),
  ];
  if (!lists.length) throw new RangeError("acrossNotices needs the filters of active or archived notices");
  const eligible = lists.map(({table, archived, where}) =>
    `SELECT o.notice_id, o.posted_date, ${archived}, o.rowid FROM notices x CROSS JOIN ${table} o ON o.notice_id = x.notice_id${where.length ? ` WHERE ${where.join(" AND ")}` : ""}`);
  // The words in a notice's title, and in its title or description. This index reads word stems: "clean" finds "cleaning".
  const said = lists.flatMap(({table, archived}) => ["{title} : ", ""].map(columns =>
    `SELECT f.rowid AS r, ${archived} AS a, ${columns ? 1 : 0} AS title${read ? ", j.value ->> 1 AS how" : ""} FROM json_each(?) j CROSS JOIN ${table}_fts f WHERE ${table}_fts MATCH '${columns}(' || ${read ? "(j.value ->> 0)" : "j.value"} || ')'`));
  // Nor does it have symbols. Of m, so that only the notices matched are read.
  const saidExact = read ? ` AND exact_text(CASE m.a ${lists.map(({table, archived}) =>
    `WHEN ${archived} THEN (SELECT CASE WHEN f.title THEN o.title ELSE o.title || ' ' || coalesce(o.description, '') END FROM ${table} o WHERE o.rowid = m.r)`).join(" ")} END, f.how)` : "";
  // The joins are written in the order they are to run in (CROSS JOIN, and + to keep an index out of it): SQLite cannot know
  // how many texts a word is in, and its own guesses took seconds. It also copies a step into each step that reads it, and
  // new versions refuse a query that comes to 1,000 tables that way: so each is read as seldom as can be, and the words are one
  // list (json_each), not a step each.
  //   t text, n notice, d posted, a archived, r its row, s how well the words match, w wording, v score
  // Only of the notices that pass the filters are all texts asked for the numbers; of the others, only the pages that are compared.
  // On one page only if that page has the numbers too.
  const lazily = numbers.length > 0 && several;
  const numbered = numbers.length > 0 || Boolean(terms.without?.numbers), [has, hasIt] = [truly(terms, "nf.text_id"), truly(terms, "t")];
  const passingParams = lists.flatMap(({params}) => params);
  const searchFor = (table: boolean): {sql: string; params: unknown[]} => {
    const passing = `eligible(n, d, a, r) AS MATERIALIZED (${eligible.join(" UNION ALL ")}),`;
    const exact = steps ? symbolSteps(terms, table, {checked: checkedPages, newest: {params: passingParams, sql: `
        ${passing}
        recent(t, d) AS MATERIALIZED (SELECT nf.text_id, max(e.d) FROM eligible e CROSS JOIN notice_files nf ON nf.notice_id = e.n WHERE nf.text_id IS NOT NULL GROUP BY 1),`}}) : undefined;
    const sql = `
      WITH ${exact ? `${exact.sql},` : `wanted(t) AS MATERIALIZED (${wanted.sql}),
        ${passing}`}
        own(t, n, d, a, r) AS MATERIALIZED (SELECT DISTINCT nf.text_id, e.n, e.d, e.a, e.r FROM eligible e CROSS JOIN notice_files nf ON nf.notice_id = e.n WHERE +nf.text_id IN (SELECT t FROM wanted)${has.sql}),
        mine(t) AS MATERIALIZED (SELECT DISTINCT t FROM own),
        matched(n, d, a, r) AS MATERIALIZED (SELECT DISTINCT n, d, a, r FROM own),
        size(ranks) AS MATERIALIZED (SELECT count(id) <= ? FROM (${signed ? `SELECT id FROM (${everyExact}) WHERE ${text("id")} IN (SELECT t FROM mine)`
          : `SELECT rowid AS id FROM passages_fts WHERE passages_fts MATCH ? AND ${text("rowid")} IN (SELECT t FROM mine)`} LIMIT ?)),

        ${signed ? `rated(id, r) AS MATERIALIZED (SELECT p.id, exact_rank(p.packed, ?, ${R.near}) FROM (SELECT id FROM (${everyExact})
          WHERE (SELECT ranks FROM size)${terms.without ? ` AND ${text("id")} IN (SELECT t FROM wanted)` : ""}) h CROSS JOIN passages p ON p.id = h.id),
        hits(id, t, s, m, near) AS MATERIALIZED (SELECT id, ${text("id")}, r ->> 0, ${text("id")} IN (SELECT t FROM mine), r ->> 1 FROM rated),` : `hits(id, t, s, m) AS MATERIALIZED (SELECT rowid, ${text("rowid")}, -bm25(passages_fts), ${text("rowid")} IN (SELECT t FROM mine) FROM passages_fts
          WHERE passages_fts MATCH ? AND (SELECT ranks FROM size) AND ${text("rowid")} IN (SELECT t FROM wanted)),
        close(id) AS MATERIALIZED (${several ? "SELECT rowid FROM passages_fts WHERE passages_fts MATCH ? AND (SELECT ranks FROM size)" : "SELECT 0 WHERE 0"}),`}
        placed(id, t, s, m, near, pages, k) AS MATERIALIZED (SELECT id, t, s, m, near, count(id) OVER (PARTITION BY t), row_number() OVER (PARTITION BY t ORDER BY near DESC, s DESC, id)
          FROM (SELECT id, t, s, m, ${signed ? "near" : several ? "id IN (SELECT id FROM close)" : "1"} AS near FROM hits)),
        picked(id, t, s, m, near, pages) AS MATERIALIZED (SELECT id, t, s / max(CASE WHEN m THEN s END) OVER (), m, near, pages
          FROM (SELECT id, t, s, m, near, pages FROM ${numbers.length && !signed ? `(SELECT * FROM placed WHERE k <= ${R.perText} ORDER BY m DESC, k, s DESC LIMIT -1) l WHERE text_has(-l.id, -1, ?, (SELECT p.packed FROM passages p WHERE p.id = l.id))` : `placed WHERE k <= ${R.perText} ORDER BY m DESC, k, s DESC`} LIMIT ?)),

        worded(id, t, s, m, near, pages, w) AS MATERIALIZED (${signed ? `SELECT p.*, wording(exact_snippet(q.packed, ?, '${OPEN_MARK}', '${CLOSE_MARK}', '', ${R.words})) FROM picked p CROSS JOIN passages q ON q.id = p.id`
          : `SELECT p.*, wording(snippet(passages_fts, 0, '${OPEN_MARK}', '${CLOSE_MARK}', '', ${R.words})) FROM ${pagesOf("picked p")} WHERE passages_fts MATCH ?`}),
        keyed(id, t, s, m, near, pages, aside, w) AS MATERIALIZED (SELECT o.id, o.t, o.s, o.m, o.near, o.pages, o.w LIKE 'x%', substr(o.w, j.value, 12) FROM worded o CROSS JOIN json_each('[2,14,26]') j WHERE length(o.w) > j.value),
        spread(w, notices) AS MATERIALIZED (SELECT w, count(DISTINCT nf.notice_id) FROM keyed k CROSS JOIN notice_files nf ON nf.text_id = k.t GROUP BY w),
        common(id, t, s, m, near, pages, aside, w, notices) AS MATERIALIZED (SELECT k.*, max(p.notices) OVER (PARTITION BY k.id) FROM keyed k CROSS JOIN spread p ON p.w = k.w),
        weighed(id, t, w, v, notices) AS MATERIALIZED (SELECT c.id, c.t, c.w, (c.s * CASE WHEN c.near THEN 1 ELSE ${R.far} END + ${R.share} * sqrt(c.pages * 1.0 / (x.passages + 3)))
          * CASE WHEN c.notices > ${R.common} THEN sqrt(${R.common} * 1.0 / c.notices) ELSE 1 END * CASE WHEN c.aside THEN ${R.aside} ELSE 1 END, c.notices FROM common c CROSS JOIN texts x ON x.id = c.t WHERE c.m),

        said(n, title, extra) AS MATERIALIZED (SELECT n, title, ${R.title} * title + ${R.described} * described
          FROM (SELECT m.n, sum(f.title) * 1.0 / ${matches.length} AS title, sum(NOT f.title) * 1.0 / ${matches.length} AS described FROM (${said.join(" UNION ALL ")}) f CROSS JOIN matched m ON m.r = +f.r AND m.a = +f.a WHERE (SELECT ranks FROM size)${saidExact} GROUP BY m.n)),
        about(n, d, a, title, extra) AS MATERIALIZED (SELECT m.n, m.d, m.a, coalesce(s.title, 0), coalesce(s.extra, 0) FROM matched m LEFT JOIN said s ON s.n = m.n),
        claimed(n, id, v, notices, taken) AS MATERIALIZED (SELECT n, id, v, notices, n <> first_value(n) OVER (PARTITION BY w ORDER BY v DESC, d DESC, n)
          FROM (SELECT o.n, w.id, w.w, w.v + b.extra AS v, w.notices, b.d FROM weighed w CROSS JOIN own o ON o.t = w.t CROSS JOIN about b ON b.n = o.n)),
        shown(n, id, v, notices, taken, k) AS MATERIALIZED (SELECT n, id, v, notices, max(taken), row_number() OVER (PARTITION BY n ORDER BY max(taken), v DESC, id) FROM claimed GROUP BY n, id),

        together(n) AS MATERIALIZED (SELECT DISTINCT n FROM own WHERE t IN (SELECT t FROM placed${lazily ? ` WHERE m AND ${textHas("t", "-1", "?", "placed.id")}` : ""})),
        scored(n, d, a, id, v, taken, notices, apart, far) AS MATERIALIZED (SELECT n, d, a, id, v, taken, notices, apart, apart AND title < ${R.titleForApart} FROM (
          SELECT b.n, b.d, b.a, b.title, s.id, coalesce(s.v, b.extra + ${R.uncompared}) AS v, s.taken, s.notices, (SELECT ranks FROM size) AND b.n NOT IN (SELECT n FROM together) AS apart
          FROM about b LEFT JOIN shown s ON s.n = b.n AND s.k = 1)),
        -- Where nothing was compared, a notice is a repeat when each of its files is in one listed before it.
        filed(n, d, a, id, v, taken, notices, apart, far, k) AS MATERIALIZED (SELECT s.*, row_number() OVER (PARTITION BY o.t ORDER BY s.far, s.v DESC, s.d DESC, s.n) FROM scored s CROSS JOIN own o ON o.n = s.n),
        ranked(n, d, a, id, v, repeated, notices, apart, far) AS MATERIALIZED (SELECT n, d, a, id, v, NOT far AND coalesce(taken, min(k) > 1), notices, apart, far FROM filed GROUP BY n),
        listed(place, n, a, id, repeated, notices, apart, far, total, repeats, left_out) AS MATERIALIZED (SELECT row_number() OVER (ORDER BY far, repeated, v DESC, d DESC, n), n, a, id, repeated, notices, apart, far,
          sum(NOT far) OVER (), sum(repeated) OVER (), sum(far) OVER () FROM ranked)
      SELECT place, n AS notice_id, a AS archived, id, repeated, notices, apart, far, total, repeats, left_out, (SELECT ranks FROM size) AS ranks${exact ? `, (SELECT count(t) > 0 FROM wanted WHERE 1${hasIt.sql}) AS elsewhere,
        (SELECT json_array(coalesce(sum(passes), 0), coalesce(sum(passes AND k <= ${checkedPages.passing}), 0), coalesce(max(others) > ${checkedPages.others}, 0)) FROM candidates) AS looked_at${table ? `, ${READY} AS ready` : ""}
      FROM (SELECT 1) LEFT JOIN listed ON` : `
      FROM listed WHERE`} place = 1 OR (place > ? AND place <= ?) ORDER BY place`;
    const params = [...(exact?.params ?? [...wanted.params, ...passingParams]), ...has.params, rankedPages, ...(signed ? everyParams : [all]), rankedPages + 1,
      ...(signed ? [hows, ...everyParams] : [all, ...(several ? [`NEAR(${matches.join(" ")}, ${R.near})`] : [])]), ...(numbers.length && !signed ? [numberHows] : []), comparedPages, signed ? hows : any,
      ...said.map(() => JSON.stringify(read ? terms.words.map(({match, symbols, how}) => [match, symbols || how.group ? JSON.stringify([how]) : null]) : matches)), ...(lazily ? [numberHows, numberHows] : []), ...(exact ? hasIt.params : []), offset, offset + limit];
    return {sql, params};
  };

  return attempt(db, async db => {
    // The table has no numbers.
    let table = steps && ![...terms.words, ...(terms.without?.symbols ?? [])].some(({how}) => how.number);
    /** The answers to some statements, with the numbers of some texts asked for first. */
    const withNumbers = async (statements: Statement[], texts?: {sql: string; params: unknown[]}) => {
      if (!numbered) return db.batch!(statements);
      const {sql, params} = askNumbers(terms, texts, several && !steps ? all : undefined);
      return (await db.batch!([db.prepare(sql).bind(...params), ...statements])).slice(1);
    };
    const passing = {sql: `SELECT DISTINCT text_id FROM notice_files WHERE text_id IS NOT NULL AND notice_id IN (SELECT notice_id FROM (${eligible.join(" UNION ALL ")}))`, params: passingParams};
    const ask = (everywhere = false) => {
      const {sql, params} = searchFor(table);
      return withNumbers([db.prepare(META).bind(), db.prepare(sql).bind(...params)], everywhere ? undefined : passing);
    };
    let [meta, {results: rows}] = await ask();
    if (table && !rows[0]?.ready) {
      table = false;
      [meta, {results: rows}] = await ask();
    }
    // Then for `elsewhere` the other notices' texts are asked too.
    if (steps && numbered && rows[0].place === null) [meta, {results: rows}] = await ask(true);
    const index_updated_at = updatedAt(meta.results);
    // The first of all comes with every page of results, for the totals; those left out have their place after the others.
    const [first] = rows;
    const [could_have, checked, others]: number[] = first?.looked_at ? JSON.parse(first.looked_at) : [0, 0, 0];
    if (steps && first.place === null) {
      return {index_updated_at, total: 0, repeats: 0, apart_left_out: 0, order: "best", elsewhere: first.elsewhere ? several ? "somewhere" : "together" : false, could_have, checked, notices: []};
    }
    if (!first) {
      const [{results: [held]}] = await withNumbers([db.prepare(`WITH found(t) AS MATERIALIZED (${wanted.sql}), wanted(t) AS MATERIALIZED (SELECT t FROM found WHERE 1${hasIt.sql}) SELECT EXISTS (SELECT t FROM wanted) AS elsewhere, `
        + `${several ? `EXISTS (SELECT 1 FROM passages_fts WHERE passages_fts MATCH ? AND ${text("rowid")} IN (SELECT t FROM wanted)${numbers.length ? ` AND ${hasNumbers("passages_fts.rowid", numbers.length)}` : ""})` : "1"} AS together`).bind(...wanted.params, ...hasIt.params, ...(several ? [all, ...(numbers.length ? [numberHows] : [])] : []))]);
      return {index_updated_at, total: 0, repeats: 0, apart_left_out: 0, order: "best", elsewhere: held.elsewhere ? held.together ? "together" : "apart" : false, could_have, checked, notices: []};
    }
    const answer = {index_updated_at, total: first.total, repeats: first.repeats, apart_left_out: first.left_out, order: first.ranks ? "best" as const : "newest" as const, elsewhere: false as const, could_have, checked};
    const results = rows.filter(({place, far}) => place > offset && place <= offset + limit && !far);
    if (!results.length) return {...answer, notices: []};

    const wordsOnly = terms.words.filter(({how}) => !how.group).map(({match}) => match);
    const plain = wantedSql(terms, ` AND ${text("passages_fts.rowid")} IN (SELECT t FROM listed)`);
    const again = steps ? symbolSteps(terms, table, {texts: "listed"}) : {params: plain.params, sql: `wanted(t) AS MATERIALIZED (${plain.sql})`};
    const shownTexts = {sql: "SELECT text_id FROM notice_files WHERE text_id IS NOT NULL AND notice_id IN (SELECT value FROM json_each(?))", params: [JSON.stringify(results.map(({notice_id}) => notice_id))]};
    const [{results: files}] = await withNumbers([db.prepare(`
      WITH chosen(n, id) AS MATERIALIZED (SELECT value ->> 0, value ->> 1 FROM json_each(?)),
        listed(n, t, file) AS MATERIALIZED (SELECT nf.notice_id, nf.text_id, min(nf.file) FROM chosen c CROSS JOIN notice_files nf ON nf.notice_id = c.n WHERE nf.text_id IS NOT NULL${has.sql} GROUP BY 1, 2),
        ${again.sql},
        ${signed ? `rated(id, r) AS MATERIALIZED (SELECT p.id, exact_rank(p.packed, ?, 0) FROM (SELECT id FROM looked WHERE has > 1 AND t IN (SELECT t FROM wanted)${unsigned.length ? ` UNION SELECT rowid FROM passages_fts WHERE passages_fts MATCH ? AND ${text("rowid")} IN (SELECT t FROM wanted)` : ""}) h CROSS JOIN passages p ON p.id = h.id),
        hits(id, s) AS MATERIALIZED (SELECT id, -(r ->> 0) FROM rated WHERE r IS NOT NULL),` : `hits(id, s) AS MATERIALIZED (SELECT rowid, bm25(passages_fts) FROM passages_fts WHERE passages_fts MATCH ? AND ${text("rowid")} IN (SELECT t FROM wanted)${numbers.length ? ` AND (${wordsOnly.length ? "rowid IN (SELECT rowid FROM passages_fts WHERE passages_fts MATCH ?) OR " : ""}exact_words((SELECT p.packed FROM passages p WHERE p.id = passages_fts.rowid), ?, '[]') > 0)` : ""}),`}
        best(id, t, s, pages, k) AS MATERIALIZED (SELECT id, ${text("id")}, s, count(id) OVER (PARTITION BY ${text("id")}), row_number() OVER (PARTITION BY ${text("id")} ORDER BY s, id) FROM hits),
        -- The page that ranked the notice comes first, and stands for its file.
        placed(n, file, id, pages, k) AS MATERIALIZED (SELECT l.n, l.file, CASE WHEN ${text("c.id")} = b.t THEN c.id ELSE b.id END, b.pages, row_number() OVER (PARTITION BY l.n ORDER BY coalesce(${text("c.id")} = b.t, 0) DESC, b.s, l.file)
          FROM best b CROSS JOIN listed l ON l.t = b.t CROSS JOIN chosen c ON c.n = l.n WHERE b.k = 1),
        shown(id, snip) AS MATERIALIZED (${read ? `SELECT i.id, exact_snippet(q.packed, ?, '', '', '${CUT}', ${SNIPPET_WORDS}) FROM (SELECT DISTINCT id FROM placed WHERE k <= ?) i CROSS JOIN passages q ON q.id = i.id`
          : `SELECT p.id, snippet(passages_fts, 0, '', '', '${CUT}', ${SNIPPET_WORDS}) FROM ${pagesOf("(SELECT DISTINCT id FROM placed WHERE k <= ?) p")} WHERE passages_fts MATCH ?`})
      SELECT p.n AS notice_id, p.file, p.pages, f.filename, f.status, f.chars, s.snip, q.page, q.at, CASE WHEN s.id IS NOT NULL THEN unpack(q.packed) END AS text
      FROM placed p CROSS JOIN notice_files f ON f.notice_id = p.n AND f.file = p.file LEFT JOIN shown s ON s.id = p.id AND p.k <= ? LEFT JOIN passages q ON q.id = s.id
      ORDER BY p.n, p.k`)
      .bind(JSON.stringify(results.map(({notice_id, id}) => [notice_id, id])), ...has.params, ...again.params, ...(signed ? [hows, ...(unsigned.length ? [anyOf(unsigned)] : []), hows, filesShown] : numbers.length ? [any, ...(wordsOnly.length ? [anyOf(wordsOnly)] : []), numberHows, hows, filesShown] : [any, filesShown, any]), filesShown)], shownTexts);
    return {...answer, notices: results.flatMap((found): AcrossNotice[] => {
      const its = files.filter(({notice_id}) => notice_id === found.notice_id);
      // Here every page of a file was looked at: one of those not looked at before can have what is to be left out.
      if (!its.length && checked < could_have) return [];
      if (!its.length) throw new Changed();
      return [{
        notice_id: found.notice_id, archived: Boolean(found.archived), repeat: Boolean(found.repeated), apart: Boolean(found.apart),
        same_wording: found.notices === null || others || checked < could_have ? null : Math.max(0, found.notices - 1), matching_files: its.length,
        files: its.filter(({snip}) => snip !== null).map(row => ({
          attachment_index: row.file, filename: row.filename, status: row.status, chars: row.chars, pages_found: row.pages, page: row.page, ...snippetAt(row),
        })),
        other_matching_files: its.filter(({snip}) => snip === null).map(({file}) => file as number).sort((a, b) => a - b),
      }];
    })};
  });
}

function snippetAt({text, snip, at}: Row): {match_offset: number | null; snippet: string} {
  const [start, end] = [snip.startsWith(CUT), snip.endsWith(CUT)];
  const words: string = snip.slice(start ? CUT.length : 0, end ? -CUT.length : undefined);
  const place = text.indexOf(words);
  return {match_offset: place < 0 ? null : at + place, snippet: `${start ? "..." : ""}${tidy(words)}${end ? "..." : ""}`};
}
