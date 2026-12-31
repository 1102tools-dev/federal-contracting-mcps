// The attachment index as the origin server opens it, over fixtures/attachment-index: for the tests of attachment search.
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {inflateSync} from "node:zlib";
import {MARKS} from "../src/attachment-search.ts";
import {cleanAttachmentText} from "../src/attachments.ts";
import type {Database} from "../src/public-types.ts";

const at = (path: string) => new URL(path, import.meta.url);
export const [A, B, C, D, E] = [..."abcde"].map(letter => letter.repeat(32));
export const bundles = JSON.parse(readFileSync(at("fixtures/attachment-index/bundles.json"), "utf8"));
export const shownText = (notice: string, file: number) => cleanAttachmentText(bundles[notice].files[file].text);

/** The origin server's connection (_index_connection in deploy/origin/sam-history/server.py). */
export function origin(): Database & {asked: string[]; sqlite: DatabaseSync} {
  const sqlite = new DatabaseSync(":memory:");
  const [open, close] = MARKS;
  sqlite.exec("PRAGMA trusted_schema = ON");
  sqlite.function("unpack", {deterministic: true}, packed => inflateSync(packed as Uint8Array).toString());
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
    sqlite.exec(readFileSync(at(file), "utf8").match(new RegExp(`CREATE TABLE IF NOT EXISTS ${table} \\([\\s\\S]*?\\n\\);`))![0].replace("EXISTS ", `EXISTS ${name}.`));
  }
  const add = (table: string, id: string, naics: string, posted: string) => {
    const row: Record<string, string | number> = {notice_id: id, is_latest: 1, naics_code: naics, posted_date: posted};
    const names = sqlite.prepare(`SELECT name, "notnull" AS needed FROM pragma_table_info('${table}')`).all().filter(({name, needed}) => needed || String(name) in row).map(({name}) => String(name));
    sqlite.prepare(`INSERT INTO ${table} (${names}) VALUES (${names.map(() => "?")})`).run(...names.map(name => row[name] ?? "x"));
  };
  add("opportunities", A, "541512", "2026-12-20");
  add("opportunities", B, "561210", "2026-12-28");
  add("opportunities", C, "541512", "2026-12-01");
  add("archived_opportunities", C, "541512", "2026-12-01");
  add("archived_opportunities", D, "541512", "2026-10-01");
  add("opportunities", E, "541512", "2026-12-10");
  const asked: string[] = [];
  const statement = (sql: string, values: any[]) => ({all: async () => {asked.push(sql); return {results: sqlite.prepare(sql).all(...values)};}});
  return {asked, sqlite, prepare: sql => ({bind: (...values) => statement(sql, values) as any}), batch: async all => Promise.all(all.map(one => one.all()))};
}
