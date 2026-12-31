// What the word index cannot tell and the attachments' text can (src/exact.ts): phrases over the end of a page, the
// reader's own notes, symbols, short codes, numbers with commas, words in capitals and words a line's end parts.
import assert from "node:assert/strict";
import {after, before, mock, test} from "node:test";
import {plainText} from "../src/exact.ts";
import {callTool} from "../src/worker.ts";
import {attachmentsD1, buildAttachments, type Attachment} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

type Args = Record<string, unknown>;
/** The open opportunities of fixture.ts. */
const MOST = 6;

/** Attachments with these texts, one opportunity each (101 to 106). */
function over(texts: string[], rows: Attachment[] = texts.map((text, i) => ({opportunity_id: 101 + i, name: `${i}.pdf`, text}))) {
  assert.ok(texts.length <= MOST);
  const env = {DB: d1(buildDatabase()), ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", rows))} as any;
  const call = async (tool: string, args: Args) => {
    const {isError, content, structuredContent} = await callTool(tool, args, env) as any;
    assert.equal(isError, false, content[0].text);
    return structuredContent;
  };
  return {
    call,
    /** Which texts are found, by place from 1, across opportunities. */
    async find(keywords: string, wanted: number[]) {
      const across = await call("search_attachments", {keywords, limit: 50});
      assert.deepEqual(across.results.map((grant: any) => grant.opportunity_id - 100).sort(), wanted, `${keywords}, across`);
      return across;
    },
    /** How often each of the words is in the only text. */
    async count(keywords: string, wanted: Record<string, number>) {
      const {results: [grant], notes} = await call("search_attachments", {keywords, opportunity_id: 101});
      assert.deepEqual(grant ? grant.attachments[0].matches_by_word : {}, wanted, keywords);
      return {grant, notes: notes as string[]};
    },
    /** Reading on at a match's offset gives the text its snippet shows. */
    async lands(result: any) {
      for (const grant of result.results) {
        for (const file of grant.attachments) {
          for (const {match_offset, snippet} of file.passages ?? [file]) {
            const {attachment_text} = await call("get_grant", {opportunity_id: grant.opportunity_id, attachment_index: file.position, attachment_offset: match_offset, attachment_max_chars: 400});
            const [shown, read] = [snippet, attachment_text.text].map(text => text.replace(/\s+/g, " ").replace(/^\.\.\.|\.\.\.$/g, "").trim());
            assert.ok(read.startsWith(shown.slice(0, 60)), `${JSON.stringify(read.slice(0, 80))} at ${match_offset}, not ${JSON.stringify(shown.slice(0, 80))}`);
          }
        }
      }
    },
  };
}
const FILLER = "Filler words here. ".repeat(60);

test("a phrase in quotes is found over the end of a page, with nothing or a page's number between its halves", async () => {
  const over3 = ["--- Page 2 ---\n", "--- Page 2 ---\n2\n", "--- Page 2 ---\n\n - 2 - \n\n"].map(mark => `${FILLER}\u{1F600} the applicant must provide a\n${mark}clear and justified rationale for it. ${FILLER}`);
  const texts = [...over3, `${FILLER}must provide a\n1\n\n--- Page 2 ---\nclear and justified rationale for it. ${FILLER}`, `must provide a\n--- Page 2 ---\nclear plan and justified rationale`, "must provide a clear and justified rationale"];
  const {find, lands} = over(texts);
  await lands(await find('"must provide a clear and justified rationale"', [1, 2, 3, 4, 6]));
  await find('"provide a clear and justified rationales"', [1, 2, 3, 4, 6]);
  await find('"must provide a clear" rationale', [1, 2, 3, 4, 5, 6]);
  await find('rationale -"must provide a clear"', []);
  // Without quotes, and for words that are far apart, nothing changes.
  await find("clear justified rationale", [1, 2, 3, 4, 5, 6]);
  for (const text of texts.slice(0, 4)) {
    const one = over([text]);
    const {grant} = await one.count('"must provide a clear and justified rationale"', {"must provide a clear and justified rationale": 1});
    assert.deepEqual(grant.words_not_found, []);
    await one.lands({results: [grant]});
  }
});

test("a phrase is counted both within a page and over the end of one", async () => {
  const {count} = over([`Determined an eligible project here. ${FILLER}\ndetermined an\n--- Page 7 ---\n7\neligible project. ${FILLER}`]);
  await count('"determined an eligible project"', {"determined an eligible project": 2});
});

test("words of a running header between the halves of a phrase are not skipped", async () => {
  const {find} = over(["must provide a\n--- Page 2 ---\nNotice of Funding Opportunity\nclear rationale"]);
  await find('"must provide a clear rationale"', []);
});

test("the reader's own notes and page markers are not found, and the same words in the file are", async () => {
  const note = "[This page was read from an image. Check figures against the original file.]";
  const {find} = over([`--- Page 1 ---\n${note}\nBudget table`, "This page was read from an image. Check figures.", "=== Sheet: Staffing Plan ===\nHours\n=== Slide 3 ===\nGoals", "=== Form content (dynamic XFA form; layout not kept) ===\nAddress"]);
  await find('"read from an image"', [2]);
  await find("image", [2]);
  await find("figures", [2]);
  await find("sheet", []);
  await find("slide", []);
  await find('"form content"', []);
  // A sheet's name is the file's own.
  await find('"staffing plan"', [3]);
  await find("budget -image", [1]);
  const one = over([`--- Page 1 ---\n${note}\nBudget image`]);
  await one.count("image", {image: 1});
  await one.count("budget", {budget: 1});
});

test("the text looked through is as long as the text, so places are the same in both", () => {
  const text = "\u{1F600} R\u00e9sum\u00e9\n--- Page 2 ---\n[This page was read from an image. Check figures against the original file.]\n=== Sheet: Plan ===\n\u001d\u0130\u00df x";
  assert.equal(plainText(text).length, text.length);
  assert.match(plainText(text), /Resume/);
});

test("the symbols + # % $ & @ and a dot in front of a word must be in the text", async () => {
  const {find} = over(["We use C++ and C# on .NET", "Section C, plan net, R D, 50 people, 500,000 people", "ASP.NET, R & D, a $ 500,000 award", "R&D at 50%, $500,000", "50 percent; mail a@b.gov", "150%, 7.50%, $1,500,000"]);
  await find("C++", [1]);
  await find('"C++"', [1]);
  await find("C+", []);
  await find("C#", [1]);
  await find(".NET", [1]);
  await find("NET", [1, 2, 3]);
  await find("R&D", [3, 4]);
  await find("50%", [4, 5]);
  await find("50 percent", [4, 5]);
  await find("$500,000", [3, 4]);
  await find('"$500,000"', [3, 4]);
  await find("500,000", [2, 3, 4]);
  await find("a@b.gov", [5]);
  await find("C -C++", [2]);
});

test("a # before a number only says number", async () => {
  await over(["Assistance Listing 84.215", "CFDA #84.215"]).find("#84.215", [1, 2]);
});

test("with one opportunity a term with symbols is named as typed", async () => {
  const {count} = over(["C++ and C, 8(a) firms, a $500,000 award"]);
  await count('C++ 8(a) "$500,000"', {"C++": 1, "8(a)": 1, "$500,000": 1});
});

test("a symbol that is not looked for is named", async () => {
  const {find} = over(["Over $500 and C++"]);
  const {notes} = await find(">$500", [1]);
  assert.ok(notes.includes('> was ignored in ">$500": the only symbols matched are +, #, %, $, & and @, and a dot in front of a word.'), notes.join("\n"));
  // Those that are looked for are not said to be ignored.
  assert.doesNotMatch((await find("$500 C++", [1])).notes.join("\n"), /ignored|not searched/);
});

test("short codes match as written and not other text", async () => {
  const {find} = over(["8(a) firms, A-10 aircraft", "7 8 A B, a 10% change, see p. 30", "8 (a) firms, P30 centers", "2 CFR 200.414(f) and 24/7", "24 7 and 200.414 or f"]);
  for (const keywords of ["8(a)", '"8(a)"']) await find(keywords, [1, 3]);
  for (const keywords of ["A-10", '"A-10"']) await find(keywords, [1]);
  for (const keywords of ["P30", '"P30"', "P-30"]) await find(keywords, [3]);
  await find("200.414(f)", [4]);
  await find('"2 CFR 200"', [4]);
  await find("24/7", [4]);
});

test("501(c)(3), SF-424, K99/R00 and R01 are found as before", async () => {
  const {find} = over(["501(c)(3) and SF-424", "501c3 and SF424", "K99/R00 and R01"]);
  await find("501(c)(3)", [1, 2]);
  await find('"SF-424"', [1, 2]);
  await find("K99/R00", [3]);
  await find("R01", [3]);
});

test("a number with commas is not the end or the start of a longer one", async () => {
  const {find} = over(["up to $1,500,000", "up to $500,000", "500,000,000 in all", "500000 people", "$500,000.00"]);
  for (const keywords of ["500,000", '"500,000"']) await find(keywords, [2, 4, 5]);
  await find("500000", [2, 4, 5]);
  await find("1,500,000", [1]);
});

test("1/2 finds the one-character fraction and not a 1 beside a 2", async () => {
  const {find} = over(["8 1/2 x 11 paper", "8 \u00bd x 11 paper", "8\u00bd x 11 paper", "Tables 1, 2 and 8"]);
  await find('"8 1/2"', [1, 2, 3]);
  await find("1/2", [1, 2]);
});

test("a name in capitals does not find another word through its plural", async () => {
  const {find} = over(["Unconscious bias", "The BIA funds it", "Two BIAs", "The bia region"]);
  await find("BIA", [2, 3, 4]);
  await find('"the BIA"', [2, 4]);
  // Keywords all in capitals are a sentence, not names.
  await over(["Rural hospitals", "Rural hospital"]).find("RURAL HOSPITAL", [1, 2]);
});

test("with one opportunity, a word that the end of a line parts is found", async () => {
  const {count, lands} = over([`${FILLER}Meet the perfor-\nmance standards. ${FILLER}`]);
  const {grant} = await count("performance", {performance: 1});
  await lands({results: [grant]});
  await count('"performance standards"', {"performance standards": 1});
});

test("attachments with the same text are searched once, and a note says which", async () => {
  const rows = ["One plan", "Two plan", "One plan", "One plan"].map((text, i) => ({opportunity_id: 101, name: `${i}.pdf`, text}));
  const said = async (some: typeof rows, keywords = "plan") => (await over([], some).call("search_attachments", {keywords, opportunity_id: 101})).notes.filter((note: string) => note.includes("same text"));
  assert.deepEqual(await said(rows), ["2 of this opportunity's 4 attachments have the same text as another one, so that text was searched once: positions 2 (same as 0) and 3 (same as 0)."]);
  for (const keywords of ["plan", "nowhere"]) {
    assert.deepEqual(await said(rows.slice(0, 3), keywords), ["1 of this opportunity's 3 attachments has the same text as another one, so that text was searched once: position 2 (same as 0)."]);
  }
  assert.deepEqual(await said(rows.slice(0, 2)), []);
});

test("texts that are gone by the time they are read fail the search and are not left out of it", async () => {
  const db = attachmentsD1(buildAttachments(":memory:", [{opportunity_id: 101, name: "0.pdf", text: "We use C++"}])) as any;
  const gone = {batch: (statements: unknown[]) => db.batch(statements), prepare: (sql: string) => (sql.startsWith("SELECT file_id, text FROM files") ? {bind: () => ({all: async () => ({results: []})})} : db.prepare(sql))};
  const {isError, content} = await callTool("search_attachments", {keywords: "C++"}, {DB: d1(buildDatabase()), ATTACHMENTS_DB: gone} as any) as any;
  assert.equal(isError, true);
  assert.match(content[0].text, /Attachment search is unavailable right now/);
});
