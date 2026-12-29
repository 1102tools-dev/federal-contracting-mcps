// What keywords find: whole words with their plurals, spellings of a compound, filler words
// and symbols. Every search case runs over the index the loader builds now and over the one it
// built before (word stems), which a database keeps until it is next built.
import assert from "node:assert/strict";
import type {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {keywordQuery, pluralForms} from "../src/keywords.ts";
import {callTool} from "../src/worker.ts";
import {d1} from "./d1.ts";
import {addGrant, buildDatabase} from "./fixture.ts";

const TITLES: Record<number, string> = {
  1: "Organic farming", 2: "Strengthening an organization", 3: "Communications equipment", 4: "Community gardens", 5: "Universal design", 6: "University teaching",
  7: "Services for a child", 8: "Services for children", 9: "Nonprofit security", 10: "Non-profit security", 11: "Healthcare staffing", 12: "Health care staffing",
  13: "K-12 lessons", 14: "K12 lessons", 15: "Rural hospitals", 16: "Cancer of the lung", 17: "Cancer of the breast", 18: "Education abroad", 19: "Educators abroad",
  20: "Housing vouchers and homelessness", 21: "Hepatitis A vaccines", 22: "Hepatitis B vaccines", 23: "Working over time", 24: "Overtime pay", 25: "Opportunity Zones planning", 26: "Zones planning",
  27: "Women in science", 28: "Statistics on policymakers", 29: "Policy makers abroad",
};

const OLD_INDEX = "CREATE VIRTUAL TABLE grants_fts USING fts5(title, description, number, agency_name, cfda, content='', contentless_delete=0, tokenize='porter unicode61 remove_diacritics 2')";
/** The index the loader built before: word stems. */
export function stemIndex(db: DatabaseSync): DatabaseSync {
  db.exec(`DROP TABLE grants_fts; ${OLD_INDEX}; INSERT INTO grants_fts (rowid, title, description, number, agency_name, cfda) `
    + "SELECT id, title, description, number, agency_name, (SELECT group_concat(number, ' ') FROM grant_cfda WHERE grant_id = id) FROM grants");
  return db;
}
function library(): DatabaseSync {
  const db = buildDatabase();
  db.exec("DELETE FROM grants; DROP TABLE grants_fts");
  db.exec(OLD_INDEX.replace("porter ", ""));
  for (const [id, title] of Object.entries(TITLES)) addGrant(db, {id: Number(id), number: `N-${1000 + Number(id)}`, title, post_date: "2026-12-01"});
  return db;
}
const NOW = d1(library());
const BEFORE = d1(stemIndex(library()));

const search = async (keywords: string, DB: unknown = NOW) => {
  const result = await callTool("search_grants", {keywords, limit: 100, sort: "newest"}, {DB} as any) as any;
  assert.equal(result.isError, false, `${keywords}: ${result.content[0].text}`);
  const {results, notes} = result.structuredContent;
  return {ids: results.map((grant: any) => grant.opportunity_id).sort((a: number, b: number) => a - b) as number[], notes: notes.join("\n") as string};
};
const both = async (keywords: string, wanted: number[]) => {
  assert.deepEqual((await search(keywords)).ids, wanted, keywords);
  assert.deepEqual((await search(keywords, BEFORE)).ids, wanted, `${keywords}, index of word stems`);
};

test("the fixture's index is the one the loader builds now, not one of word stems", () => {
  const {sql} = buildDatabase().prepare("SELECT sql FROM sqlite_master WHERE name = 'grants_fts'").get() as {sql: string};
  assert.doesNotMatch(sql, /porter/);
});

test("a word does not match an unrelated word with the same stem (organic, organization)", async () => {
  for (const [keywords, wanted] of [["organic", [1]], ["organization", [2]], ["communication", [3]], ["communities", [4]], ["universal", [5]], ["universities", [6]]] as const) {
    assert.deepEqual((await search(keywords)).ids, wanted, keywords);
    assert.ok((await search(keywords, BEFORE)).ids.includes(wanted[0]), `${keywords} still answers from an index of word stems`);
  }
});

test("child and children, woman and women: singular and plural find each other", async () => {
  for (const keywords of ["child", "children", "Children's", "childrens"]) await both(keywords, [7, 8]);
  for (const keywords of ["woman", "women's", "womens"]) await both(keywords, [27]);
  await both('"rural hospital"', [15]);
  for (const [a, b] of [["policy", "policies"], ["virus", "viruses"], ["box", "boxes"], ["analysis", "analyses"], ["fisherman", "fishermen"], ["disease", "diseases"], ["clinic", "clinics"], ["HBCU", "HBCUs"]]) {
    assert.ok(pluralForms(a).includes(b.toLowerCase()), `${a}: ${pluralForms(a)}`);
    assert.ok(pluralForms(b).includes(a.toLowerCase()), `${b}: ${pluralForms(b)}`);
  }
  for (const word of ["AIDS", "aid", "news", "DOE", "economics", "economic", "US"]) assert.deepEqual(pluralForms(word), [word.toLowerCase()]);
});

test("nonprofit, non-profit and non profit find the same; so do healthcare and health care, K12 and K-12", async () => {
  for (const keywords of ["nonprofit", "non-profit", "non profit", "Nonprofits", "non-profits"]) await both(keywords, [9, 10]);
  for (const keywords of ["healthcare", "health-care", "health care", "healthcare staffing", "health care staffing"]) await both(keywords, [11, 12]);
  for (const keywords of ["K12", "K-12", "K 12", "k\u201312"]) await both(keywords, [13, 14]);
  for (const keywords of ["policymaker", "policy makers", "policy-maker"]) await both(keywords, [28, 29]);
});

test("words side by side that are no compound are not joined, and a joined word is not taken apart into another meaning", async () => {
  assert.equal(keywordQuery("rural health").match, '("rural" OR "rurals") AND ("health" OR "healths")');
  assert.deepEqual((await search("overtime")).ids, [24]);
  assert.deepEqual((await search("over time")).ids, [23]);
});

test("filler words do not break a search (grants for rural hospitals), and a note says they were not required", async () => {
  for (const keywords of ["grants for rural hospitals", "funding opportunities for the rural hospitals", "Grants for Rural Hospitals"]) await both(keywords, [15]);
  assert.match((await search("grants for rural hospitals")).notes, /Not required in keywords: "grants", "for"\./);
  assert.doesNotMatch((await search("rural hospitals")).notes, /Not required/);
  assert.doesNotMatch((await search("rural and hospitals")).notes, /Not required/);
});

test("filler words stay where they carry meaning: in quotes, alone, or in a name", async () => {
  await both('"cancer of the lung"', [16]);
  await both('"grants" cancer', []);
  await both("of the", [16, 17]);
  await both("hepatitis A", [21]);
  await both("opportunity zones", [25]);
  assert.equal(keywordQuery("land grant colleges").notes.length, 0);
  assert.match(keywordQuery("not for profit").match, /"not for profit"/);
});

test("cancer -lung leaves lung out, and says so", async () => {
  for (const keywords of ["cancer -lung", "cancer NOT lung", "cancer \u2212lung", 'cancer -"the lung"', "-lung cancer", "cancer NOT (lung)", "cancer NOT the lung", "cancer -(lung OR liver)"]) await both(keywords, [17]);
  await both("services -child", []);
  assert.match((await search("cancer -lung")).notes, /Opportunities that mention "lung" were left out\./);
  assert.match((await search("cancer -lung", BEFORE)).notes, /same root/);
  const only = await callTool("search_grants", {keywords: "-cancer"}, {DB: NOW} as any) as any;
  assert.match(only.content[0].text, /keywords only says what to leave out\./);
  // A hyphen inside a word and a dash between words leave nothing out.
  await both("non-profit security", [9, 10]);
  await both("cancer - lung", [16]);
  assert.match(keywordQuery("COVID -19").notes.join(), /"-19" was read as "19"/);
});

test("housing/homelessness is two words, not a phrase", async () => {
  for (const keywords of ["housing/homelessness", "homelessness,housing", "homelessness+housing", "homelessness&housing", "homelessness:housing"]) await both(keywords, [20]);
  assert.equal(keywordQuery("R&D").match, '"R D"');
});

test("educat* finds every word that starts that way", async () => {
  await both("educat*", [18, 19]);
  await both("nonprof*", [9, 10]);
  await both('"rural hosp*"', [15]);
  assert.match(keywordQuery("ab*").notes.join(), /at least three/);
  for (const keywords of ["*cancer", "can*cer", "wom?n"]) assert.match(keywordQuery(keywords).notes.join(), /only a \* at the end/, keywords);
  assert.deepEqual(keywordQuery("what is cancer?").notes.filter(note => note.startsWith("*")), []);
});

test("title:cancer, | and an unpaired quotation mark are ignored with a note", async () => {
  for (const keywords of ["title:cancer", "Title: cancer", 'title:"cancer"']) {
    await both(keywords, [16, 17]);
    assert.match((await search(keywords)).notes, /title: was ignored in keywords/i);
  }
  for (const keywords of ["cancer|lung", "cancer | lung", "cancer or lung"]) {
    await both(keywords, [16]);
    assert.match((await search(keywords)).notes, /(?:\||OR) was ignored in keywords: every word must match/);
  }
  await both('"cancer', [16, 17]);
  assert.match((await search('"cancer')).notes, /no partner/);
});

test("the index in use is looked at on every call: one rebuilt under the same load is noticed", async () => {
  const sqlite = stemIndex(library());
  const local = d1(sqlite);
  assert.match((await search("cancer -lung", local)).notes, /same root/);
  sqlite.exec(`DROP TABLE grants_fts; ${OLD_INDEX.replace("porter ", "")}; INSERT INTO grants_fts (rowid, title) SELECT id, title FROM grants`);
  assert.doesNotMatch((await search("cancer -lung", local)).notes, /same root/);
  assert.deepEqual((await search("organic", local)).ids, [1]);
});

test("no keywords cause a syntax error, on either index", async () => {
  const pieces = ["cancer", "NOT", "AND", "OR", "NEAR", "not", "or", "of", "-", "\u2212", "*", '"', "\u201c", "(", ")", "|", "/", ":", "title:", "^", "~", "?", "+", "&", "'s", "'", "\\", "{", "}", "[", "]", ",", ".", ";", " ", " ", " ", "K12", "non",
    "profit", "health", "care", "93.1", "\u65e5\u672c", "\u0301", "\u{1e900}", "\u0000", "e\u0301", "1", "a", "--", "<", "=", "%", "_", "$"];
  let seed = 7;
  const next = (n: number) => (seed = (seed * 48271) % 2147483647) % n;
  const sqlite = [library(), stemIndex(library())].map(db => db.prepare("SELECT count(*) FROM grants_fts WHERE grants_fts MATCH ?"));
  const cases = Array.from({length: 4000}, () => Array.from({length: 1 + next(12)}, () => pieces[next(pieces.length)]).join("").slice(0, 300));
  cases.push("-a ".repeat(100), "x " + "-ab1 ".repeat(59), "nonprofit ".repeat(30), "z".repeat(300), "(".repeat(300), "a* ".repeat(100), "health care ".repeat(25));
  for (const keywords of cases) {
    for (const [i, statement] of sqlite.entries()) {
      let match: string;
      try {
        ({match} = keywordQuery(keywords, i === 1));
      } catch (error) {
        assert.match(String(error), /no searchable words|only says what to leave out/, keywords);
        continue;
      }
      assert.doesNotThrow(() => statement.all(match), JSON.stringify([keywords, match]));
    }
  }
});
