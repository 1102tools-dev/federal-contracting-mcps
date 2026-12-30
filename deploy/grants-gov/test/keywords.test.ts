// What keywords find: whole words with their plurals, spellings of a compound, filler words
// and symbols. Every search case runs over the index the loader builds now and over the one it
// built before (word stems), which a database keeps until it is next built.
import assert from "node:assert/strict";
import type {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {keywordQuery, pluralForms, SAME_SUBJECT} from "../src/keywords.ts";
import {callTool} from "../src/worker.ts";
import {attachmentsD1, buildAttachments} from "./attachments-fixture.ts";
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
    "profit", "health", "care", "93.1", "\u65e5\u672c", "\u0301", "\u{1e900}", "\u0000", "e\u0301", "1", "a", "--", "<", "=", "%", "_", "$", "AI/AN", "Phase", "I", "I/II", "501c3", "Ph.D.", "what", "for", "grants", "nurse", "10.310", "ALN", "NOT A REQUEST",
    "I'm", "don't", "\u2019re", "in kind", "for profit", "Attachment", "B", "IT", "cost share", "letter* of", "SF-424", "25,000", "25000", "15%", "percent", "#", "number", "R26AS00349", "\u0001", "\u0002"];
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

// ---------- round 2 ----------

/** A database of these titles, ids from 1, whose own search is `find`. */
function titled(...titles: string[]) {
  const db = library();
  db.exec("DELETE FROM grants; DROP TABLE grants_fts");
  db.exec(OLD_INDEX.replace("porter ", ""));
  titles.forEach((title, i) => addGrant(db, {id: i + 1, number: `N-${1001 + i}`, title, post_date: "2026-12-01", cfda: title.startsWith("Listed") ? ["10.310"] : []}));
  const DB = d1(db);
  return async (keywords: string, wanted: number[]) => {
    const found = await search(keywords, DB);
    assert.deepEqual(found.ids, wanted, `${keywords}: ${keywordQuery(keywords).match}`);
    return found.notes;
  };
}

test("AI/AN, HIV/AIDS, K/T and 9/11 are one term each, not two words", async () => {
  const find = titled("AI/AN health", "AI for health", "HIV/AIDS care", "HIV care and aids to living", "K/T boundary", "K maps and T cells", "9/11 responders", "11 projects in 9 states", "Study of lung cancer", "AIAN health");
  for (const keywords of ["AI/AN health", "ai/an health", "health AI/AN", '"AI/AN" health']) await find(keywords, keywords.includes('"') ? [1] : [1, 10]);
  assert.doesNotMatch(await find("AI/AN", [1, 10]), /Not required/);
  for (const keywords of ["HIV/AIDS", "hiv/aids"]) await find(keywords, [3]);
  await find("K/T", [5]);
  await find("9/11", [7]);
  assert.match(await find("health -AI/AN", [2]), /mention "AI AN" were left out/);
  // Longer words and two agencies are still separate words, and "and/or" is no name.
  await find("cancer/lung", [9]);
  assert.equal(keywordQuery("NIH/NSF").match, '("NIH" OR "nihs") AND ("NSF" OR "nsfs")');
  assert.equal(keywordQuery("cancer and/or lung").match, keywordQuery("cancer or lung").match);
});

test("a dash inside a pasted title leaves nothing out, and every such title finds its own grant", async () => {
  const titles = ["BJA FY 2026 Invited to Apply -Byrne Discretionary Community Project Grants/Byrne Discretionary Grants Program", "Rural Communities Opioid Response Program (RCORP)-Technical Assistance",
    'The "Bridge"-Building Program', "Notice of Intent --Recreational Assistants", "Family Planning -(Florida)-Statewide", "Learning Center -The American Center", "Research \u2013 Phase\u2014Two", "Youth \u2013Led -\u2013Work",
    "THIS IS NOT A REQUEST FOR APPLICATIONS- Trail Study", "Research (Clinical Trial NOT Allowed)", "TEST - DO NOT APPLY TO THIS"];
  const find = titled(...titles);
  for (const [i, title] of titles.entries()) {
    // " -Word" and " -(Word" are how a word is left out, so those two titles still say it.
    if (i === 4 || i === 7) assert.match((await search(title)).notes, /were left out/);
    else assert.doesNotMatch(await find(title, [i + 1]), /left out/, title);
  }
  for (const keywords of ["program -technical", "program NOT technical", "-technical program", "program (-technical)", "PROGRAM NOT TECHNICAL"]) assert.match(await find(keywords, [1, 3]), /mention "technical" were left out/i, keywords);
});

test("Phase I, Title I, Part B and Type 1 keep their numeral or letter, beside its word", async () => {
  const find = titled("SBIR Phase I", "SBIR Phase II, part I decided", "Title I schools", "Title for schools I like", "Part B services", "Part of plan B services", "Type 1 diabetes", "Type 2 diabetes, 1 year", "Phases I and II", "Phase I/II trial",
    "World War I letters", "World War II letters, I think", "Grades K-12", "Track A", "A track record");
  assert.doesNotMatch(await find("SBIR Phase I", [1]), /Not required/);
  await find("phase i", [1, 9, 10]);
  await find("phase 1", [1, 9, 10]);
  await find("SBIR Phase II", [2]);
  await find("Phase I/II", [10]);
  await find("Title I schools", [3]);
  await find("Part B", [5]);
  for (const keywords of ["Type 1 diabetes", "Type I diabetes"]) await find(keywords, [7]);
  await find("World War I", [11]);
  for (const keywords of ["grades K-12", "grade K 12"]) await find(keywords, [13]);
  await find("Track A", [14]);
  assert.match(await find("I track", [14, 15]), /"i"/);
});

test("arts does not match state-of-the-art, nor works work", async () => {
  const find = titled("State-of-the-art laboratories", "Arts education", "The art of teaching", "Public works", "Public work");
  await find("arts", [2]);
  await find('"the arts"', []);
  await find("art", [1, 2, 3]);
  await find("public works", [4]);
  await find("state-of-the-art", [1]);
  for (const word of ["news", "physics", "economics", "mathematics", "arts", "works"]) assert.deepEqual(pluralForms(word), [word]);
});

test("words for one subject find each other both ways, each pair in the list", async () => {
  const words = SAME_SUBJECT.flat();
  assert.equal(new Set(words).size, words.length, "no word is in two entries");
  const find = titled(...SAME_SUBJECT.flat());
  for (const group of SAME_SUBJECT) {
    const ids = group.map(word => words.indexOf(word) + 1).sort((a, b) => a - b);
    for (const word of group) await find(word, ids);
  }
  for (const [a, b] of [["genetics", "genetic"], ["pediatrics", "pediatric"], ["diagnostics", "diagnostic"], ["nurse", "nursing"], ["farm", "farmers"], ["disabled", "disabilities"], ["tribe", "tribal"], ["homeless", "homelessness"]]) {
    assert.ok(SAME_SUBJECT.some(group => group.includes(a) && group.includes(b)), `${a}, ${b}`);
  }
  // Quotes ask for the word itself, and a minus leaves out only what its note names.
  await find('"nursing"', [words.indexOf("nursing") + 1]);
  assert.match(keywordQuery("hospital -nursing").match, /NOT \("nursing" OR "nursings"\)$/);
  for (const [a, b] of [["education", "educational"], ["economics", "economic"], ["biology", "biological"], ["geology", "geological"], ["community", "communication"], ["organic", "organization"]]) {
    assert.doesNotMatch(keywordQuery(a).match, new RegExp(`"${b}"`));
    assert.doesNotMatch(keywordQuery(b).match, new RegExp(`"${a}"`));
  }
});

test("a question finds what its subject finds, and a note names the words not required", async () => {
  const find = titled("Rural hospitals", "Museums for all", "Libraries", "STEM outreach", "Opioid prevention", "Search and rescue", "Open science", "World Health Organization (WHO) centers", "Centers", "Ocean currents", "Small farm loans");
  for (const [keywords, wanted] of [["What grants are available for rural hospitals?", 1], ["looking for funding opportunities for museums", 2], ["upcoming grants for libraries", 3], ["current federal grants for libraries", 3],
    ["I am looking for grants to fund STEM outreach", 4], ["show me grants about opioid prevention", 5], ["Are there any open grants for museums?", 2], ["How can I get money for my small farm?", 11], ["what funding is currently open for libraries", 3]] as const) {
    assert.match(await find(keywords, [wanted]), /^Not required in keywords: "/m, keywords);
  }
  assert.match(await find("What grants are available for rural hospitals?", [1]), /Not required in keywords: "what", "grants", "are", "available", "for"\./);
  // The same words as a subject stay.
  for (const [keywords, wanted] of [["search and rescue", [6]], ["open science", [7]], ["WHO centers", [8]], ["ocean current", [10]], ['"available" museums', []]] as const) {
    assert.doesNotMatch(await find(keywords, [...wanted]), /Not required/, keywords);
  }
});

test("501c3 and 501(c)(3), PhD and Ph.D., 3D and 3-D, H1B and H-1B find each other", async () => {
  const find = titled("For a 501(c)(3)", "For a 501c3", "For a 501c(3)", "For a 501(c)(4)", "PhD training", "Ph.D. training", "3D printing", "3-D printing", "H-1B skills", "PreK teachers", "Pre-K teachers");
  for (const keywords of ["501c3", "501(c)(3)", "501 c 3", "501(c)3", "501c(3)", "501 (c) (3)", '"501(c)(3)"', "501C3s", "(501c3)"]) await find(keywords, [1, 2, 3]);
  await find("501c4", [4]);
  assert.match(await find("a -(501c3) training", [5, 6]), /left out/);
  for (const keywords of ["PhD", "Ph.D.", "Ph D", "PhDs", "ph.d", "Ph.D.s"]) await find(keywords, [5, 6]);
  for (const keywords of ["3D", "3-D"]) await find(keywords, [7, 8]);
  for (const keywords of ["H1B", "H-1B"]) await find(keywords, [9]);
  for (const keywords of ["prek", "pre-k"]) await find(keywords, [10, 11]);
});

test("ALN 10.310 and CFDA 10.310 find by assistance listing number", async () => {
  const find = titled("Listed", "Assistance for 10 people");
  for (const keywords of ["ALN 10.310", "CFDA 10.310", "CFDA number 10.310", "Assistance Listing 10.310", "ALN #10.310", "10.310"]) await find(keywords, [1]);
  assert.match(await find("ALN 10.310", [1]), /Not required in keywords: "aln"\./);
  await find("assistance", [2]);
});

// ---------- round 3 ----------

/** The same search over attachments that hold these texts, one opportunity each, in fixture.ts's order of IDs. */
function attached(...texts: string[]) {
  const env = {DB: d1(buildDatabase()), ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", texts.map((text, i) => ({opportunity_id: 101 + i, name: `${i}.pdf`, text}))))};
  return async (keywords: string) => {
    const {isError, content, structuredContent} = await callTool("search_attachments", {keywords, limit: 50}, env as any) as any;
    assert.equal(isError, false, content[0].text);
    return {ids: structuredContent.results.map((grant: any) => grant.opportunity_id - 100).sort((a: number, b: number) => a - b) as number[], notes: structuredContent.notes.join("\n") as string};
  };
}
/** These texts as titles and as attachments (six at most, the open opportunities of fixture.ts): keywords must find the same in both. */
function everywhere(...texts: string[]) {
  assert.ok(texts.length <= 6);
  const [titles, files] = [titled(...texts), attached(...texts)];
  return async (keywords: string, wanted: number[]) => {
    const notes = await titles(keywords, wanted);
    const inFiles = await files(keywords);
    assert.deepEqual(inFiles.ids, wanted, `${keywords}, in attachments`);
    return {titles: notes, files: inFiles.notes};
  };
}

test("I'm, we're, I'd and don't break no question (\"I'm looking for grants for museums\" found 0 of 7)", async () => {
  const find = everywhere("Museums for all", "Services for veterans", "Nonprofit museum", "Projects that require cost sharing");
  for (const mark of ["'", "\u2019", "\u2018", "\u02bc"]) {
    for (const [keywords, wanted] of [["I'm looking for grants for museums", [1, 3]], ["We're a nonprofit looking for museum grants", [3]], ["I'd like grants for veterans", [2]], ["we've a museum", [1, 3]], ["What'll fund museums?", [1, 3]],
      ["WE'RE LOOKING FOR MUSEUMS", [1, 3]]] as const) await find(keywords.replaceAll("'", mark), [...wanted]);
    for (const keywords of ["Which grants don't require cost sharing?", "grants that DON'T require cost sharing"]) {
      const {titles, files} = await find(keywords.replaceAll("'", mark), [4]);
      for (const notes of [titles, files]) assert.match(notes, /^"don't" was left out of the search\. To leave out a word, write -word or NOT word\.$/m);
    }
  }
  assert.match((await find("I'm looking for grants for museums", [1, 3])).titles, /Not required in keywords: "i", "looking", "for", "grants"\./);
  // Other apostrophes are as they were, and quotes keep the words.
  for (const [a, b] of [["Alzheimer's", "Alzheimer"], ["women's", "women"], ["c\u00f4te d'ivoire", "c\u00f4te d\u2019ivoire"]]) assert.equal(keywordQuery(a).match, keywordQuery(b).match);
  assert.equal(keywordQuery('"don\'t apply"').match, '("don t apply" OR "don t applies")');
});

test("words in front of an opportunity or listing number are not required (\"grant number R26AS00349\" found 0)", async () => {
  const find = titled("Listed", "Number of assistance announcements", "COVID-19 relief", "Disaster assistance for COVID-19");
  for (const keywords of ["CFDA#10.310", "CFDA #10.310", "ALN#10.310", "CFDA No.10.310", "CFDA no. 10.310", "ALN: 10.310"]) await find(keywords, [1]);
  const DB = d1(buildDatabase());
  for (const number of ["DE-FOA-0009001", "de-foa-0009001"]) {
    for (const words of ["", "grant number ", "Grant No. ", "opportunity number ", "Opportunity Number: ", "funding opportunity number ", "FOA ", "FOA: ", "NOFO ", "NOFO #", "NOFA ", "Funding Opportunity Announcement (FOA) Number "]) {
      assert.deepEqual((await search(words + number, DB)).ids, [104], words + number);
    }
  }
  assert.match((await search("grant number DE-FOA-0009001", DB)).notes, /Not required in keywords: "grant", "number"\./);
  for (const number of ["R26AS00349", "PAR-25-243", "24-522", "84.184H", "84.215"]) assert.equal(keywordQuery(`NOFO number ${number}`).match.includes("number") || keywordQuery(`CFDA number ${number}`).match.includes("number"), false, number);
  // Elsewhere they are words like any other.
  await find("number", [2]);
  await find("assistance COVID-19", [4]);
  assert.match(keywordQuery("number of announcements").match, /"number".*"announcements"/);
});

test("for profit, in kind and at risk keep their first word, and find what the hyphenated word finds", async () => {
  const find = everywhere("For-profit organizations", "Non-profit organizations", "In-kind gifts of any kind", "A kind gift in hand", "At-risk youth", "Youth and risk");
  for (const keywords of ["for profit organizations", "for-profit organizations", "For Profit Organizations", "grants for for profit organizations", '"for profit"']) await find(keywords, [1]);
  for (const keywords of ["in kind", "in-kind", "in kind gifts"]) await find(keywords, [3]);
  for (const keywords of ["at risk youth", "at-risk youth"]) {
    const {titles} = await find(keywords, [5]);
    assert.doesNotMatch(titles, /Not required/);
  }
  for (const pair of ["for profit", "in kind", "at risk", "in person", "on campus", "on site", "on line", "on going"]) assert.equal(keywordQuery(pair).match, keywordQuery(pair.replace(" ", "-")).match);
  await find("organizations -for-profit", [2]);
  assert.match(keywordQuery("looking for profit sharing").match, /^\("profit" OR/);
  assert.match(keywordQuery("not for profit").match, /"not for profit"/);
  assert.doesNotMatch(keywordQuery("in kindergarten").match, /in kind/);
});

test("a label keeps its letter or number beside it (\"Attachment B\" found 439 for 23)", async () => {
  const find = everywhere("Attachment B, budget", "Attachment A, plan B", "Vitamin D intake", "Vitamins, Washington, D.C.", "Section 106 review", "Section 2 of 106 pages");
  await find("Attachment B", [1]);
  await find("attachment b", [1]);
  await find("Attachment A", [2]);
  await find("vitamin D", [3]);
  await find("Section 106", [5]);
  for (const label of ["Appendix", "Exhibit", "Schedule", "Factor", "Criterion", "Goal", "Objective", "Priority", "Hepatitis", "Volume", "Step", "Component"]) {
    for (const numeral of ["B", "2"]) assert.match(keywordQuery(`${label} ${numeral}`).match, new RegExp(`^\\("${label.toLowerCase()} ${numeral}" OR [^)]*\\)$`), `${label} ${numeral}`);
  }
  assert.match(keywordQuery("Form 990").match, /"form 990"/);
  // A year is no label's number, and "a" and "I" can be small words.
  assert.doesNotMatch(keywordQuery("application form 2026").match, /form 2026/);
  assert.equal(keywordQuery("form a partnership").match, keywordQuery("form partnership").match);
  assert.doesNotMatch(keywordQuery("which form I need for housing").match, /form I/i);
});

test("a quoted phrase finds the plural in front of \"of\" or \"for\" too (\"letter of intent\" 75, \"letters of intent\" 112)", async () => {
  const find = everywhere("A letter of intent", "Letters of intent", "Institutions of higher education", "Requests for proposals", "A letter about the intent", "National Institutes of Health");
  for (const keywords of ['"letter of intent"', '"letters of intent"', "\u201cletter of intent\u201d", '"Letters of Intent"']) await find(keywords, [1, 2]);
  for (const keywords of ['"institution of higher education"', '"institutions of higher education"']) await find(keywords, [3]);
  await find('"request for proposal"', [4]);
  await find('"letter of inten*"', [1, 2]);
  await find('"National Institute of Health"', [6]);
  await find('intent -"letters of intent"', [5]);
  // Only that word and the last one vary: four wordings, however long the phrase.
  assert.equal(keywordQuery('"the full letter of intent of a small rural applicant"').match.split(" OR ").length, 4);
  assert.equal(keywordQuery('"rural health clinic"').match, '("rural health clinic" OR "rural health clinics")');
});

test("cost share, cost sharing and cost shared find each other in every spelling; match and matching stay apart", async () => {
  const find = everywhere("A cost share", "Cost sharing", "Cost-shared work", "Shares in the cost", "A cost match", "Cost matching");
  for (const words of ["cost share", "cost sharing", "cost shared", "cost shares", "Cost Sharing"]) {
    for (const keywords of [words, words.replace(" ", "-"), `"${words}"`, `"${words.replace(" ", "-")}"`]) await find(keywords, [1, 2, 3]);
  }
  await find('"a cost sharing"', [1]);
  await find("cost-share*", [1, 2, 3]);
  await find("cost -cost-share", [4, 5, 6]);
  for (const keywords of ["cost match", '"cost match"', "cost-match"]) await find(keywords, [5]);
  for (const keywords of ["cost matching", '"cost matching"']) await find(keywords, [6]);
});

test("a search of only small words looks for the one that says most (\"how to apply\" searched \"to\")", async () => {
  for (const [keywords, match] of [["how to apply", '("apply" OR "applies")'], ["how do I apply", '("apply" OR "applies")'], ["what does it fund", '("fund" OR "funds")'], ["find grants", '("grants" OR "grant")'], ["of the", '"of" AND ("the" OR "thes")']]) {
    assert.equal(keywordQuery(keywords).match, match, keywords);
  }
});

test("IT in capitals is a term beside its neighbor, not the pronoun", async () => {
  const find = everywhere("Health IT adoption", "Health as it is", "IT security", "Security where it matters", "IT");
  await find("health IT", [1]);
  await find("HEALTH IT", [1]);
  await find("IT security", [3]);
  await find("grants for health IT", [1]);
  await find("IT", [1, 2, 3, 4, 5]);
  await find("health it", [1, 2]);
  assert.equal(keywordQuery("what does it do for health").match, keywordQuery("health").match);
  assert.match(keywordQuery("AI/AN health").match, /^\("AI AN" OR "AIAN" [^)]*\) AND \("health" OR "healths"\)$/);
});

test("15% and 15 percent, 25000 and $25,000 find each other", async () => {
  const find = everywhere("A rate of 15% indirect", "A rate of 15 percent indirect", "Up to $25,000 each", "Up to 25000 each", "Over $1,500,000 in all", "CFDA 25.000");
  for (const keywords of ["15% indirect", "15 percent indirect", "15 per cent indirect", "15-percent indirect", '"15% indirect"', '"15 percent indirect"', '"rate of 15%"', '"rate of 15 percent"']) await find(keywords, [1, 2]);
  for (const keywords of ['"to $25,000"', '"to 25000"', '"25000 each"', '"25,000 each"']) await find(keywords, [3, 4]);
  for (const keywords of ["25000 each", "$25,000 each", "25,000 each"]) await find(keywords, [3, 4]);
  for (const keywords of ["1500000", "$1,500,000", '"$1,500,000"']) await find(keywords, [5]);
  // Listing numbers, codes and numbers with a zero in front are not amounts.
  for (const keywords of ["93.242", "DE-FOA-0003642", "0003642", "PAR-25-243"]) assert.doesNotMatch(keywordQuery(keywords).match, / OR /, keywords);
  assert.match(keywordQuery("COVID -25,000").notes.join(), /"-25,000" was read as "25,000", a number to look for; write NOT 25,000/);
});

test("a star inside quotes is said to be ignored", async () => {
  const find = everywhere("A letter of intent");
  const {titles, files} = await find('"letter* of intent"', [1]);
  for (const notes of [titles, files]) assert.match(notes, /^\* was ignored after "letter": in double quotes it works only at the end of the last word\.$/m);
  for (const keywords of ['"can*cer care"', '"the *cancer"']) assert.match(keywordQuery(keywords).notes.join(), /only a \* at the end/);
  for (const keywords of ['"letter of inten*"', '"letter of inten"*', '"letter of intent"']) assert.deepEqual(keywordQuery(keywords).notes, [], keywords);
});

test("quotes keep the joined, hyphenated and spaced spellings (\"SF-424\" found 239 of 608)", async () => {
  const find = everywhere("SF-424 form for nonprofit organizations", "SF424 form for non-profit organizations", "K12 health care", "K-12 healthcare", "Subaward", "Sub-award");
  for (const keywords of ['"SF-424"', '"SF424"', '"SF 424"', "SF-424", '"SF-424 form"', '"SF424 form"', '"nonprofit"', '"non-profit"', '"non profit"', '"nonprofit organization"', '"non-profit organizations"']) await find(keywords, [1, 2]);
  for (const keywords of ['"K-12"', '"K12"', '"health care"', '"healthcare"', '"K-12 health care"', '"K12 healthcare"']) await find(keywords, [3, 4]);
  for (const keywords of ['"subaward"', '"sub-award"']) await find(keywords, [5, 6]);
  // The words are still side by side, and a common word is not taken apart.
  await find('"organizations nonprofit"', []);
  assert.equal(keywordQuery('"research training"').match, '("research training" OR "research trainings")');
  assert.equal(keywordQuery('"over time"').match, '("over time" OR "over times")');
});

test("nothing found for several words: a note says every word is required, in all three tools", async () => {
  const find = everywhere("Rural hospitals", "Museums");
  const {titles, files} = await find("rural museums", []);
  assert.match(titles, /^Nothing matched: every word in keywords is required\. Try fewer words\.$/m);
  assert.match(files, /^Nothing matched: every word in keywords is required, all in one attachment\. Try fewer words\.$/m);
  const counted = await callTool("summarize_grants", {keywords: "rural zebra", group_by: "agency"}, {DB: NOW} as any) as any;
  assert.match(counted.structuredContent.notes.join("\n"), /^Nothing matched: /m);
  for (const [keywords, wanted] of [["zebra", []], ['"rural museum"', []], ["the zebra", []], ["rural hospitals", [1]]] as const) {
    const notes = await find(keywords, [...wanted]);
    assert.doesNotMatch(notes.titles + notes.files, /Nothing matched/, keywords);
  }
});

test("nothing found because of another filter: the note on what that left out is given, not advice on keywords that did match", async () => {
  const DB = d1(buildDatabase());
  const ask = async (name: string, args: object) => (await callTool(name, args as any, {DB} as any) as any).structuredContent;
  for (const [name, more] of [["search_grants", {}], ["summarize_grants", {group_by: "agency"}]] as const) {
    // "food safety" is one unrestricted opportunity; "planned grid" has no ceiling.
    for (const [args, pattern] of [[{keywords: "food safety", eligibility: ["06"]}, /1 more opportunity matches the rest of this search but is filed as Unrestricted/], [{keywords: "planned grid", min_award_ceiling: 5}, /^min_award_ceiling left out 1 /m]] as const) {
      const {total_matches, notes} = await ask(name, {...args, ...more});
      assert.equal(total_matches, 0);
      assert.match(notes.join("\n"), pattern);
      assert.doesNotMatch(notes.join("\n"), /Nothing matched/);
    }
    // The same filters with keywords nothing has.
    const {notes} = await ask(name, {keywords: "food zebra", eligibility: ["06"], ...more});
    assert.match(notes.join("\n"), /^Nothing matched: every word in keywords is required\. Try fewer words\.$/m);
    assert.doesNotMatch(notes.join("\n"), /more opportunit/);
  }
});

test("a phrase of many compounds stays a small query, and runs", () => {
  const sqlite = library().prepare("SELECT count(*) FROM grants_fts WHERE grants_fts MATCH ?");
  for (const keywords of [`"${"non-profit K-12 health care of 25,000 ".repeat(8).slice(0, 298)}"`, '"non-a of cost share" '.repeat(13), '"SF-424 10%" '.repeat(23)]) {
    const {match} = keywordQuery(keywords.slice(0, 300));
    assert.ok(match.length < 30_000, `${match.length}`);
    assert.doesNotThrow(() => sqlite.all(match));
  }
});

test("cases of rounds 1 and 2 that round 3's hunt ran again and no test had", async () => {
  const find = everywhere("HIV care", "HIV/AIDS care", "AIDS and HIV", "Phase II trial", "Na\u00efve patients with cancer", "Cancer of the lung");
  await find("HIV/AIDS", [2]);
  await find("HIV AIDS", [2, 3]);
  for (const keywords of ["cancer (-lung)", "cancer -lung", "-lung cancer"]) await find(keywords, [5]);
  for (const keywords of ["Phase II", "Phase 2", "phase ii"]) await find(keywords, [4]);
  for (const keywords of ["naive", "na\u00efve"]) await find(keywords, [5]);
  for (const [a, b] of [["PAR-25-243", "par-25-243"], ["ALN: 10.310", "10.310"], ["CFDA 84.215", "84.215"], ["looking for funding opportunities for museums", "museums"], ["What grants are available for rural hospitals?", "rural hospitals"]]) {
    assert.equal(keywordQuery(a).match.toLowerCase(), keywordQuery(b).match.toLowerCase(), a);
  }
});
