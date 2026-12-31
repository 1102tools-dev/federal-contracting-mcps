// What keywords find: whole words with their plurals, spellings of a compound, filler words
// and symbols. Every search case runs over the index the loader builds now and over the one it
// built before (word stems), which a database keeps until it is next built.
import assert from "node:assert/strict";
import type {DatabaseSync} from "node:sqlite";
import {after, before, mock, test} from "node:test";
import {keywordQuery, pluralForms, SAME_SUBJECT} from "../src/keywords.ts";
import {callTool} from "../src/worker.ts";
import {attachmentsD1, buildAttachments} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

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
    "I'm", "don't", "\u2019re", "in kind", "for profit", "Attachment", "B", "IT", "cost share", "letter* of", "SF-424", "25,000", "25000", "15%", "percent", "#", "number", "R26AS00349", "\u0001", "\u0002",
    "NEAR/5", "NEAR(", ", 5)", "no", "form", "SF", "424", "A.I.", "U.S.", "not for profit", "I-II", "^2", "part", "200", "PI/PD", "PAR25-243", "all", "open"];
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
    // " -Word", " --Word" and " -(Word" are how a word is left out, so those three titles still say it.
    if (i === 3 || i === 4 || i === 7) assert.match((await search(title)).notes, /were left out/);
    else assert.doesNotMatch(await find(title, [i + 1]), /were left out/, title);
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
  for (const keywords of ['"to 25000"', '"25000 each"', '"25,000 each"']) await find(keywords, [3, 4]);
  for (const keywords of ["25000 each", "25,000 each"]) await find(keywords, [3, 4]);
  // In attachments the dollar sign must be there too.
  const [titles, files] = [titled("Up to $25,000 each", "Up to 25000 each"), attached("Up to $25,000 each", "Up to 25000 each")];
  for (const keywords of ['"to $25,000"', "$25,000 each"]) {
    await titles(keywords, [1, 2]);
    assert.deepEqual((await files(keywords)).ids, [1], keywords);
  }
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

// ---------- round 4 ----------

test("common request wordings find what their subject finds (\"List grants for museums\" found 0 of 7), and subjects keep the same words", async () => {
  const find = everywhere("Museums for all", "Open access publishing", "Open source tools", "Help desk staffing", "List of rivers", "Apply machine learning");
  for (const keywords of ["Help me find grants for museums", "List grants for museums", "Get grants for museums", "museum grants I can apply for", "grants to apply for museums", "open museum grants", "upcoming museum grants",
    "im looking for grants for museums", "Im looking for museum grants", "I'm trying to find grants for museums", "need a grant for museums", "list of all open grants for museums", "all grants for museums", "museum grants open now", "grants open to museums"]) {
    const {titles, files} = await find(keywords, [1]);
    for (const notes of [titles, files]) {
      assert.match(notes, /^Not required in keywords: "/m, keywords);
      assert.equal(/To search by status, use the statuses setting\.$/m.test(notes), /open|upcoming/.test(keywords), keywords);
    }
  }
  for (const [keywords, wanted] of [["open access", 2], ["open access grants", 2], ["open source grants", 3], ["help desk", 4], ["help desk grants", 4], ["list of rivers", 5], ["apply machine learning", 6]] as const) {
    const word = keywords.split(" ")[0];
    assert.match(keywordQuery(keywords).match, new RegExp(`"${word}"`), keywords);
    await find(keywords, [wanted]);
  }
  for (const phrase of ["invited to apply", "help me", "open museum"]) assert.match(keywordQuery(`"${phrase}" grants`).match, new RegExp(`"${phrase}"`));
  assert.match(keywordQuery("invited to apply").match, /"apply"/);
  assert.match(keywordQuery("IM injection").match, /"IM"/);
});

test("form 424, standard form 424, SF 424, SF-424 and SF424 are one form (37, 36, 246 and 632 of 634)", async () => {
  const find = everywhere("Submit the SF-424", "Submit the SF424", "Submit Form 424", "Submit Standard Form 424", "Submit Standard Form (SF) 424", "Form of 424 pages, San Francisco (SF)");
  for (const words of ["form 424", "Standard Form 424", "SF 424", "SF-424", "SF424", "Form SF-424", "Standard Form (SF) 424", "sf 424"]) {
    for (const keywords of [words, `"${words}"`, `submit ${words}`]) await find(keywords, [1, 2, 3, 4, 5]);
  }
  for (const [a, b] of [["form 424A", "SF-424A"], ["SF LLL", "SF-LLL"], ["standard form 1199", "SF1199"]]) assert.equal(keywordQuery(a).match.toLowerCase(), keywordQuery(b).match.toLowerCase());
  // Another agency's form is not a standard form, and a number that only begins so is none.
  assert.doesNotMatch(keywordQuery("Form 990").match, /sf/i);
  for (const number of ["N0001426SF002", "SF-25-001"]) assert.doesNotMatch(keywordQuery(number).match, /form/);
});

test("a section or part is found the other ways a text gives it (\"2 CFR part 200\" 588 of 655)", async () => {
  const find = everywhere("2 CFR Part 200", "2 CFR \u00a7 200.306 applies", "2 C.F.R. 200", "Parts 180 and 200 of 2 CFR", "Part 1, $200 for 2 CFR books", "Sections 503 and 504 and Sec. 106");
  await find("2 CFR part 200", [1, 2, 3, 4]);
  await find("part 200", [1, 2, 3, 4]);
  await find("section 504", [6]);
  await find("Section 106", [6]);
});

test("not for profit is nonprofit, and for profit alone is not", async () => {
  const find = everywhere("Nonprofit clinics", "Non-profit clinics", "Not for profit clinics", "Not-for-profits", "For-profit clinics", "Profit of clinics");
  for (const keywords of ["not for profit", "not-for-profit", "Not-for-profits", "nonprofit", "non-profit", "nonprofits", '"not for profit"', '"nonprofit"']) await find(keywords, [1, 2, 3, 4]);
  for (const keywords of ["not for profit clinics", '"nonprofit clinics"', '"not-for-profit clinic"']) await find(keywords, [1, 2, 3]);
  await find("clinics -nonprofit", [5, 6]);
  assert.doesNotMatch(keywordQuery("for profit").match, /non|not/);
});

test("health IT is health information technology too, and an empty answer says how IT was read", async () => {
  const find = everywhere("Health IT adoption", "Rural Health Information Technology", "Information technology modernization", "Health as it is");
  await find("health IT", [1, 2]);
  await find("rural health IT", [2]);
  await find("IT modernization", [3]);
  const {titles, files} = await find("housing IT", []);
  for (const notes of [titles, files]) assert.match(notes, /^IT in keywords was read as information technology and looked for right beside its neighbor: "housing IT" or "housing information technology"\.$/m);
  assert.doesNotMatch((await find("health IT", [1, 2])).titles, /IT in keywords/);
  assert.match((await find("IT housing", [])).titles, /"IT housing" or "information technology housing"/);
});

test("US and U.S., DC and D.C., AI and A.I. find the same", async () => {
  const find = everywhere("U.S. territories", "US territories", "Washington, D.C.", "Washington DC", "AI tools", "Rule 12.a.i. tools");
  for (const keywords of ["US territories", "U.S. territories", '"US territories"', '"U.S. territories"']) await find(keywords, [1, 2]);
  for (const keywords of ["Washington DC", "Washington, D.C."]) await find(keywords, [3, 4]);
  for (const keywords of ["AI", "A.I.", "A.I", "A.I. tools", '"A.I. tools"']) await find(keywords, [5]);
  assert.equal(keywordQuery("give us grants for museums").match, keywordQuery("museums").match);
});

test("no cost sharing looks for cost sharing, and points to the setting", async () => {
  const find = everywhere("Cost sharing rules", "No cost sharing", "Matching funds");
  const note = /^("(?:no|without)" was left out of the search\. )?Keywords find (?:opportunities|attachments) that mention cost sharing or matching, required or not\. For those that do not require it, set cost_sharing to false in search_grants\.$/m;
  for (const [keywords, wanted] of [["no cost sharing", [1, 2]], ["without cost sharing", [1, 2]], ["No required cost share", [1, 2]], ['no "cost sharing"', [1, 2]], ["without matching funds", [3]]] as const) {
    const {titles, files} = await find(keywords, [...wanted]);
    for (const notes of [titles, files]) assert.match(notes.match(note)?.[1] ?? "", /^"(?:no|without)"/, keywords);
  }
  assert.match((await find("don't want cost sharing", [])).titles, note);
  for (const keywords of ['"no cost sharing"', "cost sharing", "no smoking", "cost -sharing"]) assert.ok(!keywordQuery(keywords).notes.some(text => note.test(text)), keywords);
  await find('"no cost sharing"', [2]);
});

test("unquoted letter-of-intent finds what the quoted phrase finds (91 and 112 of 182)", async () => {
  const find = everywhere("A letter of intent", "Letters of intent", "A letter about the intent");
  for (const keywords of ["letter-of-intent", "letters-of-intent", '"letter of intent"']) await find(keywords, [1, 2]);
  await find("letter -letters-of-intent", [3]);
});

test("nested parentheses: a group to leave out ends at its own closing one", async () => {
  const find = everywhere("Cancer", "Cancer of the lung", "Cancer of the prostate", "Cancer of the breast");
  for (const keywords of ["cancer -(lung OR (breast) prostate)", "cancer NOT (lung (breast) prostate)", "cancer -((lung) (breast OR prostate))"]) await find(keywords, [1]);
  await find("-(lung (breast)) prostate", [3]);
});

test("slashed words in either order; a long and a short one are two words", async () => {
  const find = everywhere("The PI/PD", "The PD/PI", "AI in STEM", "AI/AN health", "An AI tool", "HIV/AIDS");
  for (const keywords of ["PI/PD", "PD/PI"]) await find(keywords, [1, 2]);
  for (const keywords of ["STEM/AI", "AI/STEM"]) await find(keywords, [3]);
  await find("AI/AN", [4]);
  await find("HIV/AIDS", [6]);
});

test("NEAR/5 and NEAR(a b, 5): the number is not looked for, and a note says NEAR was ignored", async () => {
  const find = everywhere("Cancer of the lung", "Cancer 5");
  for (const keywords of ["cancer NEAR/5 lung", "NEAR(cancer lung, 5)", "NEAR(cancer lung,10)", "cancer NEAR lung"]) assert.match((await find(keywords, [1])).titles, /^NEAR was ignored in keywords/m);
});

test("a symbol ignored inside a word leaves the word whole", async () => {
  const find = everywhere("Cancer care", "Can cer");
  for (const keywords of ["cancer^2", "can*cer", "cancer~2", '"can*cer care"', "cancer^1.5"]) assert.match((await find(keywords, [1])).titles, /were ignored inside or before a word/, keywords);
  // A mark that stands for a lost apostrophe parts the words, as in the file.
  assert.match(keywordQuery("Haiti?s prisons").match, /"Haiti s"/);
});

test("Phase I-II is phases I and II, not III", async () => {
  const find = everywhere("Phase I-II trial", "Phase I and Phase II trials", "Phase III trial", "Phase I trial", "Phase I/II trial");
  for (const keywords of ["Phase I-II", "Phase I/II", "Phase I\u2013II"]) await find(keywords, [1, 2, 5]);
  assert.doesNotMatch(keywordQuery("I-II").match, /III/);
});

test("words in single quotes are a phrase, and a note says so; apostrophes are not quotes", async () => {
  const find = everywhere("A letter of intent", "Intent of a letter", "The farmers' and ranchers' market");
  for (const keywords of ["'letter of intent'", "\u2018letter of intent\u2019"]) {
    const {titles, files} = await find(keywords, [1]);
    for (const notes of [titles, files]) assert.match(notes, /^Words in single quotes were read as a phrase: "letter of intent"\.$/m);
  }
  await find("letter -'letter of intent'", [2]);
  for (const keywords of ["farmers' and ranchers' market", "ranchers' and farmers' market"]) assert.doesNotMatch((await find(keywords, [3])).titles, /single quotes/);
  assert.doesNotMatch(keywordQuery("'museums' grants").notes.join(), /single quotes/);
});

test("PAR25-243 finds PAR-25-243", async () => {
  const find = everywhere("See PAR-25-243", "See PAR-25-244");
  for (const keywords of ["PAR25-243", "PAR-25-243", "NOFO PAR25-243"]) await find(keywords, [1]);
});

test("nothing found: the advice is about the keywords only when they are the cause", async () => {
  const env = {DB: d1(buildDatabase()), ATTACHMENTS_DB: attachmentsD1()};
  const ask = async (name: string, args: object) => ((await callTool(name, args as any, env as any)) as any).structuredContent;
  for (const [name, more] of [["search_grants", {}], ["summarize_grants", {group_by: "agency"}]] as const) {
    for (const [args, pattern] of [
      [{keywords: "cancer research", agency: "DOE"}, /^The keywords match 1 opportunity with the statuses searched, but the other filters leave it out\. Change or remove a filter rather than the keywords\.$/m],
      [{keywords: "research", assistance_listing: "15.423"}, /^The keywords match 2 opportunities with the statuses searched, but the other filters leave all of them out\./m],
      [{keywords: "cancer research", closing_to: "2020-01-01", statuses: ["posted", "forecasted", "closed", "archived"]}, /^The keywords match 1 opportunity, but the other filters leave it out\./m],
      [{keywords: "turbine testing"}, /^The keywords match 1 opportunity, but none with the statuses searched\. Change statuses to include it, or try other keywords\.$/m],
      [{keywords: "cancer zebra", agency: "DOE"}, /^Nothing matched: every word in keywords is required\. Try fewer words\.$/m],
    ] as const) {
      const {total_matches, notes} = await ask(name, {...args, ...more});
      assert.equal(total_matches, 0, JSON.stringify(args));
      assert.match(notes.join("\n"), pattern);
      assert.equal(notes.filter((text: string) => /^(?:Nothing matched|The keywords match)/.test(text)).length, 1);
    }
    const {notes} = await ask(name, {keywords: "cancer research", agency: "Department of Foo", ...more});
    assert.match(notes.join("\n"), /No agency name or code matched/);
    assert.doesNotMatch(notes.join("\n"), /Nothing matched|The keywords match/);
  }
  const files = await ask("search_attachments", {keywords: "lobbying certification", agency: "DOI"});
  assert.ok(files.total_matches === 0 && files.notes.includes("The keywords match attachments, but the other filters leave out every opportunity that has them. Change or remove a filter rather than the keywords."));
  assert.doesNotMatch((await ask("search_attachments", {keywords: "lobbying certification", agency: "Department of Foo"})).notes.join("\n"), /Nothing matched|The keywords match/);
  assert.match((await ask("search_attachments", {keywords: "lobbying zebra", agency: "DOI"})).notes.join("\n"), /^Nothing matched: /m);
});
