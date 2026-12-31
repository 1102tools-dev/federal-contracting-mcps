// The attachment index as the origin server opens it, over fixtures/attachment-index: for the tests of attachment search.
import {createHash} from "node:crypto";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {inflateSync} from "node:zlib";
import {MARKS} from "../src/attachment-search.ts";
import {cleanAttachmentText} from "../src/attachments.ts";
import type {Database} from "../src/public-types.ts";

const at = (path: string) => new URL(path, import.meta.url);
export const [A, B, C, D, E] = [..."abcde"].map(letter => letter.repeat(32));
export const [N1, N2, N3, N4, N5, N6, N7, N8] = [..."12345678"].map(digit => digit.repeat(32));
/** Its file is scanned: the reader says so on each page (IMAGE_PAGE_TEXT). */
export const SCANNED = "9".repeat(32);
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

/** The origin server's connection (_index_connection in deploy/origin/sam-history/server.py). Titles are "x" but for these, and so is
 * the rest of a notice but for what `more` says of it. */
export function origin(titles: Record<string, string> = {}, more: Record<string, Record<string, string | number>> = {}): Database & {asked: string[]; sqlite: DatabaseSync} {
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
  sqlite.exec(`ATTACH '${at("fixtures/attachment-index/index.sqlite").pathname}' AS idx; ATTACH ':memory:' AS active; ATTACH ':memory:' AS archive`);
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
  for (const [i, id] of [N1, N2, N3, N4, N5, N6, N7, N8].entries()) add("opportunities", id, `11${i + 1}000`, `2026-12-${20 - i}`);
  for (const id of Object.keys(more)) if (![A, B, C, D, E, N1, N2, N3, N4, N5, N6, N7, N8].includes(id)) add("opportunities", id, "541512", "2026-12-01");  // not in the index
  for (const table of ["opportunities", "archived_opportunities"]) sqlite.exec(`INSERT INTO ${table}_fts (${table}_fts) VALUES ('rebuild')`);
  const asked: string[] = [];
  const statement = (sql: string, values: any[]) => ({all: async () => {asked.push(sql); return {results: sqlite.prepare(sql).all(...values)};}});
  return {asked, sqlite, prepare: sql => ({bind: (...values) => statement(sql, values) as any}), batch: async all => Promise.all(all.map(one => one.all()))};
}
