// The attachment index as the origin server opens it, over fixtures/attachment-index: for the tests of attachment search.
import {createHash} from "node:crypto";
import {copyFileSync, mkdtempSync, readFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {DatabaseSync} from "node:sqlite";
import {deflateSync, inflateSync} from "node:zlib";
import {MARKS} from "../src/attachment-search.ts";
import {cleanAttachmentText} from "../src/attachments.ts";
import type {Database} from "../src/public-types.ts";

const at = (path: string) => new URL(path, import.meta.url);
export const [A, B, C, D, E] = [..."abcde"].map(letter => letter.repeat(32));
export const [N1, N2, N3, N4, N5, N6, N7, N8] = [..."12345678"].map(digit => digit.repeat(32));
/** Its file is scanned: the reader says so on each page (IMAGE_PAGE_TEXT). */
export const SCANNED = "9".repeat(32);
/** Files with C++, .NET, OASIS+ and the like, with the same words without the symbols, and with a page of each. */
export const [SIGNS, PLAIN, MIXED] = ["1a", "1b", "1c"].map(pair => pair.repeat(16));
export const bundles = JSON.parse(readFileSync(at("fixtures/attachment-index/bundles.json"), "utf8"));
export const shownText = (notice: string, file: number) => cleanAttachmentText(bundles[notice].files[file].text);

/** _wording in deploy/origin/sam-history/server.py, whose own cases are in tests/test_sam_attachments_index.py. */
function wording(marked: string): string {
  const [before, ...rest] = marked.split(MARKS[0]);
  const after = rest.join("").split(MARKS[1]).slice(1).join("");
  const words = (part: string) => part.toLowerCase().match(/\p{L}+/gu) ?? [];
  const [left, right] = [words(before), words(after)];
  const runs = [["b", ...left.slice(-4), "#", ...right.slice(0, 4)], ...(left.length < 8 ? [] : [["l", ...left.slice(-8)]]), ...(right.length < 8 ? [] : [["r", ...right.slice(0, 8)]])];
  return (/\[\s*\]\s*(?:\(\d+\)\s*)?(?:\S+\s+){0,4}$/.test(before) ? "x" : " ") + runs.map(run => createHash("sha256").update(run.join(" ")).digest("hex").slice(0, 12)).join("");
}

/** _Term and the exact_ functions in deploy/origin/sam-history/server.py, for texts without accents. Tests of the server's own, asked by the
 * Worker, are in tests/test_sam_across_notices_origin.py. */
const places = (text: string, hows: unknown): [from: number, to: number, which: number][] => JSON.parse(String(hows)).flatMap(({words, gaps, star, group}: any, which: number) => {
  const escaped = (part: string) => part.replace(/[$+.]/g, "\\$&");
  const gap = (part: string) => part.replace(/(.)\1*/g, (run, sign) => (sign === " " ? "[\\W_]*" : sign === "&" ? "\\s*&\\s*" : sign === "." ? "(?<![a-z\\d.])\\." : `(?<!${escaped(sign)})${escaped(run)}(?!${escaped(sign)})`));
  const signs = gaps.some((part: string) => part.trim());
  const find = words.map((forms: string[], i: number) => `${i ? (gaps[i].trim() ? gap(gaps[i]) : "[\\W_]+") : gaps[0] ? gap(gaps[0]) : `(?<![a-z\\d])${signs && /^\d/.test(forms[0]) ? "(?<!\\d[.,])" : ""}`}(?:${forms.join("|")})`).join("")
    + (gaps.at(-1) ? gap(gaps.at(-1)) : star ? "[a-z\\d]*" : `(?![a-z\\d])${signs && /\d$/.test(words.at(-1)[0]) ? "(?!,\\d{3})" : ""}`);
  const long = group ? [...text.matchAll(/(?<!\d)(?<!\d[.,])(\d{1,3}(?:,\d{3})+)(?!\d)(?:\.\d+)?/g)].map(({0: all, 1: whole, index}) => [index, index + whole.length, index + all.length]) : [];
  return [...text.matchAll(new RegExp(find, "gi"))].map(({0: match, index}) => [index, index + match.length, which])
    .filter(([from, to]) => !long.some(([start, end, last]) => (start < from && from < last) || (start < to && to < end)));
}).sort((a: number[], b: number[]) => a[0] - b[0]);
/** _symbol_keys there: which words of symbol_words to read for a term. */
const keys = (hows: string, bit: (i: number) => number) => JSON.parse(hows).flatMap(({words, gaps, star}: any, i: number) => {
  const found = words.flatMap(([word, ...others]: string[], n: number) => {
    const [before, after] = [gaps[n].match(/([^ ])\1*$/)?.[0] ?? "", gaps[n + 1].match(/^([^ .])\1*/)?.[0] ?? ""];
    const open = star && n === words.length - 1;
    return others.length ? [] : [...(before ? [[before + word, open ? "\u{10ffff}" : ""]] : []), ...(after && !open ? [[word + after, ""]] : [])];
  }).sort(([a]: string[], [b]: string[]) => b.length - a.length)[0];
  if (!found) return [null];
  const [key, more] = [found[0].toLowerCase(), found[1]], whole = words.length === 1 && !star && !key.includes("&") && key.length === gaps.join("").length + words[0][0].length;
  return [[key, key + more, bit(i), Number(whole)], ...(whole || more ? [] : [[`${key} `, `${key} `, bit(i), 0]])];
});
const unpacked = (packed: unknown) => inflateSync(packed as Uint8Array).toString();
const SIGNED: Record<string, (...args: any[]) => string | number | null> = {
  exact_words: (packed, wanted, unwanted) => [...new Set(places(unpacked(packed), wanted).map(([, , which]) => 2 << which))].reduce((sum, bit) => sum + bit, places(unpacked(packed), unwanted).length ? 1 : 0),
  exact_text: (text, how) => (how === null || places(String(text ?? ""), how).length ? 1 : 0),
  exact_spans: (packed, hows, own) => JSON.stringify(places(unpacked(packed), hows).filter(([from]) => from < own).flatMap(([from, to]) => [from, to])),
  exact_rank: (packed, hows) => {
    const has = places(unpacked(packed), hows);
    return has.length ? JSON.stringify([has.length, Number(new Set(has.map(([, , which]) => which)).size === JSON.parse(hows).length)]) : null;
  },
  exact_snippet: (packed, hows, open, close, cut) => {
    const text = unpacked(packed), [from, to] = places(text, hows)[0];
    return `${from > 60 ? cut : ""}${text.slice(from > 60 ? from - 60 : 0, from)}${open}${text.slice(from, to)}${close}${text.slice(to, to + 60)}${to + 60 < text.length ? cut : ""}`;
  },
};

/** The origin server's connection (_index_connection in deploy/origin/sam-history/server.py). Titles are "x" but for these, and so is
 * the rest of a notice but for what `more` says of it. Without `filled`, as while symbol_words lacks some texts, and without `numbers` a
 * server from before text_has. `file`: another index. */
export function origin(titles: Record<string, string> = {}, more: Record<string, Record<string, string | number>> = {}, {filled = true, numbers = true, file = at("fixtures/attachment-index/index.sqlite").pathname} = {}): Database & {asked: string[]; sqlite: DatabaseSync} {
  const sqlite = new DatabaseSync(":memory:");
  const [open, close] = MARKS;
  sqlite.exec("PRAGMA trusted_schema = ON");
  sqlite.function("unpack", {deterministic: true}, packed => inflateSync(packed as Uint8Array).toString());
  sqlite.function("wording", {deterministic: true}, marked => wording(String(marked)));
  sqlite.function("match_spans", {deterministic: true}, (marked, own) => {
    const spans: number[] = [];
    let place = 0;
    for (const [i, piece] of String(marked).split(open).entries()) {
      const [match, after] = i ? piece.split(close) : ["", piece];
      if (i && place >= Number(own)) break;
      if (i) spans.push(place, place + match.length);
      place += match.length + after.length;
    }
    return JSON.stringify(spans);
  });
  sqlite.function("symbol_keys", (wanted, unwanted) => {
    const all = [...keys(String(wanted), i => 2 << i), ...keys(String(unwanted), () => 1)];
    return filled && !all.includes(null) ? JSON.stringify(all) : null;
  });
  for (const [name, answer] of Object.entries(SIGNED)) sqlite.function(name, {deterministic: true, varargs: true}, answer);
  const known = new Set<string>();
  if (numbers) sqlite.function("text_has", (text, which, hows, packed) => {
    const asked = `${text} ${which} ${hows}`;
    if (packed !== null) {
      const has = new Set(places(unpacked(packed), hows).map(([, , place]) => place));
      if (Number(which) < 0 ? has.size === JSON.parse(String(hows)).length : has.has(Number(which))) known.add(asked);
    }
    return Number(known.has(asked));
  });
  sqlite.exec(`ATTACH '${file}' AS idx; ATTACH ':memory:' AS active; ATTACH ':memory:' AS archive`);
  for (const [name, file] of [["active", "../schema.sql"], ["archive", "../history-schema.sql"]]) {
    const table = name === "active" ? "opportunities" : "archived_opportunities";
    for (const kind of [`TABLE IF NOT EXISTS ${table} \\(`, `VIRTUAL TABLE IF NOT EXISTS ${table}_fts USING`])
      sqlite.exec(readFileSync(at(file), "utf8").match(new RegExp(`CREATE ${kind}[\\s\\S]*?\\n\\);`))![0].replace("EXISTS ", `EXISTS ${name}.`));
  }
  const add = (table: string, id: string, naics: string, posted: string) => {
    const row: Record<string, string | number> = {notice_id: id, is_latest: 1, naics_code: naics, posted_date: posted, title: titles[id] ?? "x", ...more[id]};
    const names = sqlite.prepare(`SELECT name, "notnull" AS needed FROM pragma_table_info('${table}')`).all().filter(({name, needed}) => needed || String(name) in row).map(({name}) => String(name));
    sqlite.prepare(`INSERT INTO ${table} (${names}) VALUES (${names.map(() => "?")})`).run(...names.map(name => row[name] ?? "x"));
  };
  add("opportunities", A, "541512", "2026-12-20");
  add("opportunities", B, "561210", "2026-12-28");
  add("opportunities", C, "541512", "2026-12-01");
  add("archived_opportunities", C, "541512", "2026-12-01");
  add("archived_opportunities", D, "541512", "2026-10-01");
  add("opportunities", E, "541512", "2026-12-10");
  add("opportunities", SCANNED, "238220", "2026-12-05");
  for (const [i, id] of [SIGNS, PLAIN, MIXED].entries()) add("opportunities", id, "333517", `2026-11-1${i}`);
  for (const [i, id] of [N1, N2, N3, N4, N5, N6, N7, N8].entries()) add("opportunities", id, `11${i + 1}000`, `2026-12-${20 - i}`);
  for (const id of Object.keys(more)) if (![A, B, C, D, E, N1, N2, N3, N4, N5, N6, N7, N8].includes(id)) add("opportunities", id, "541512", "2026-12-01");  // not in the index
  for (const table of ["opportunities", "archived_opportunities"]) sqlite.exec(`INSERT INTO ${table}_fts (${table}_fts) VALUES ('rebuild')`);
  const asked: string[] = [];
  const statement = (sql: string, values: any[]) => ({all: async () => {asked.push(sql); return {results: sqlite.prepare(sql).all(...values)};}});
  return {asked, sqlite, prepare: sql => ({bind: (...values) => statement(sql, values) as any}), batch: async all => Promise.all(all.map(one => one.all()))};
}

/** The path of a copy of the index with one more notice. A file has its text's passages as the job stores them, or `same`, the number of an
 * earlier file with the same text. */
export function indexWith(notice: string, files: {filename: string; chars: number; passages?: {page?: number; at: number; text: string}[]; same?: number}[]): string {
  const path = join(mkdtempSync(join(tmpdir(), "attachment-index-")), "index.sqlite");
  copyFileSync(at("fixtures/attachment-index/index.sqlite"), path);
  const sqlite = new DatabaseSync(path);
  const texts: number[] = [];
  sqlite.prepare("INSERT INTO notices VALUES (?, 'x')").run(notice);
  for (const [i, {filename, chars, passages = [], same}] of files.entries()) {
    texts.push(same === undefined ? 5_000 + i : texts[same]);
    sqlite.prepare("INSERT INTO notice_files VALUES (?, ?, ?, 'ok', ?, ?)").run(notice, i, filename, chars, texts[i]);
    if (same === undefined) sqlite.prepare("INSERT INTO texts VALUES (?, ?, ?, ?)").run(texts[i], Buffer.from(`${notice}${i}`), chars, passages.length);
    for (const [n, {page = null, at, text}] of passages.entries()) {
      const id = texts[i] * 65_536 + n;
      sqlite.prepare("INSERT INTO passages VALUES (?, ?, ?, ?, ?)").run(id, page, at, text.length, deflateSync(text));
      sqlite.prepare("INSERT INTO passages_fts (rowid, text) VALUES (?, ?)").run(id, text);
    }
  }
  sqlite.close();
  return path;
}
