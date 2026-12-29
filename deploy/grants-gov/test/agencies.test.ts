// Agency matching over every agency code and name in Grants.gov's file
// (test/agency-list.json: code, name, top-level code and name).
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {byDepartment, byOffice, matchAgencies, type Agency} from "../src/agencies.ts";
import {FILED_ELSEWHERE, FILED_UNDER, NAMES, PART_OF} from "../src/agency-names.ts";

const LIST: Agency[] = (JSON.parse(readFileSync(new URL("agency-list.json", import.meta.url), "utf8")) as [string, string | null, string, string][])
  .map(([code, name, top, topName]) => ({code, name, top, topName}));
const under = (code: string, parent: string) => parent.endsWith("*") ? code.startsWith(parent.slice(0, -1)) : code === parent || code.startsWith(`${parent}-`);
const all = (...parents: string[]) => LIST.map(agency => agency.code).filter(code => parents.some(parent => under(code, parent)));
const EDUCATION = all("ED", "DOL-OPE", "DOL-OESE", "DOL-OCTAE", "HHS-OPE", "HHS-OESE");
const codes = (text: string) => matchAgencies(text, LIST).codes;

test("every agency is found by its code and by its name in the file, with every office under it", () => {
  for (const {code, name} of LIST) {
    const own = all(code);
    for (const text of name === null ? [code] : [code, name, code.toLowerCase(), name.toUpperCase()]) {
      const found = new Set(codes(text));
      assert.deepEqual(own.filter(each => !found.has(each)), [], `${text} for ${code}`);
    }
  }
});

test("every listed full name and abbreviation means exactly its agency's codes, all of which are in the file", () => {
  for (const [parents, names] of NAMES) {
    for (const parent of parents) assert.ok(all(parent).length, parent);
    for (const name of names) assert.deepEqual(codes(name), all(...parents), name);
  }
  for (const [parents, offices] of FILED_UNDER) {
    for (const office of offices) {
      for (const text of [office.short, office.name, ...office.also ?? []]) {
        const match = matchAgencies(text, LIST);
        assert.deepEqual([match.codes, match.whole, match.named], [all(...parents), [], []], text);
        assert.deepEqual(match.unfiled.map(unfiled => [unfiled.office.short, unfiled.codes]), [[office.short, match.codes]], text);
      }
    }
  }
});

test("full names the file cuts at 50 characters are found (SAMHSA, NTIA and EMCBC gave zero)", () => {
  assert.deepEqual(codes("Substance Abuse and Mental Health Services Administration"), ["HHS-SAMHS", "HHS-SAMHS-SAMHSA"]);
  assert.deepEqual(codes("SAMHSA"), ["HHS-SAMHS", "HHS-SAMHS-SAMHSA"], "its parent code too");
  assert.deepEqual(codes("National Telecommunications and Information Administration"), ["DOC-NTIA"]);
  assert.deepEqual(codes("Environmental Management Consolidated Business Center"), ["DOE-EMCBC"]);
  // Without an entry in the list of names: from the cut name alone.
  const cut = [{code: "X-1", name: "Office of Extremely Long Names That Run Past the Li", top: "X", topName: "X"}];
  assert.deepEqual(matchAgencies("Office of Extremely Long Names That Run Past the Limit", cut).codes, ["X-1"]);
});

test("an agency filed under several codes is found under all of them (NOAA gave zero open, ARPA-H five of sixteen)", () => {
  assert.deepEqual(codes("National Oceanic and Atmospheric Administration"), ["DOC-DOCNOAAERA", "DOC-NOAA"]);
  assert.deepEqual(codes("Advanced Research Projects Agency for Health"), ["ARPAH", "HHS-ARPAH"]);
  assert.deepEqual(codes("DOE"), all("DOE", "PAMS"));
});

test("common spellings of a department or agency are read (each gave zero or a part)", () => {
  const cases: [string, string[]][] = [
    ["US Department of Education", EDUCATION], ["U.S. Department of Education", EDUCATION], ["United States Department of Education", EDUCATION], ["Education Department", EDUCATION],
    ["Department of Interior", all("DOI")], ["Interior Dept.", all("DOI")], ["the Department of the Interior", all("DOI")], ["Justice Department", all("USDOJ")],
    ["National Institutes of Health (NIH)", all("HHS-NIH11")], ["NIH (National Institutes of Health)", all("HHS-NIH11")], ["National Institute of Health", all("HHS-NIH11")],
    ["HHS-NIH", all("HHS-NIH11")], ["HHS/NIH", all("HHS-NIH11")], ["N.I.H.", all("HHS-NIH11")],
    ["National Institutes of Health, Department of Health and Human Services (HHS-NIH11)", all("HHS-NIH11")],
    ["U.S. DOT", all("DOT")], ["U.S.DOT", all("DOT")], ["US DOT", all("DOT")], ["Health & Human Services", all("HHS", "ARPAH")],
    ["Centers for Medicare & Medicaid Services", all("HHS-CMS", "HHS-OS-OCIIO")], ["USDA Forest Service", ["USDA-FS"]], ["FEMA Region 5", ["DHS-DHS-R5"]],
    ["Department of Energy (Golden Field Office)", ["DOE-GFO"]], ["U.S. Embassy in Kenya", ["DOS-KEN"]], ["USAID Kenya", ["USAID-EAF", "USAID-KEN"]],
    ["Bureau of Democracy, Human Rights, and Labor", ["DOS-DRL"]], ["Women's Bureau", ["DOL-ETA-WB", "DOL-WB"]],
  ];
  for (const [text, expected] of cases) assert.deepEqual(codes(text), expected, text);
  for (const text of ["US", "the", "Atlantis", "FTC", "???", ""]) assert.deepEqual(codes(text), [], text);
});

test("a short name means the well-known agency, not letters inside other codes (NCI gave CDC, NEA the State Department, War the Navy)", () => {
  assert.deepEqual(codes("NCI"), all("HHS-NIH11"));
  assert.deepEqual(codes("War"), all("DOD"));
  assert.deepEqual(codes("Department of War"), all("DOD"));
  const arts = matchAgencies("NEA", LIST);
  assert.deepEqual(arts.codes, all("NEA"));
  assert.deepEqual(arts.remarks, ["Another office has the same letters in its code and is not included: Bureau of Near Eastern Affairs, Department of State (DOS-NEA). To search it instead, use that code."]);
  assert.deepEqual(codes("DOS-NEA"), all("DOS-NEA"));
  // Country codes: State's mission to Italy is not the International Trade Administration.
  assert.deepEqual(codes("ITA"), ["DOC-ITA"]);
  // A code that reads as another department's abbreviation says so.
  const treasury = matchAgencies("USDOT", LIST);
  assert.deepEqual({codes: treasury.codes, named: treasury.named, remarks: treasury.remarks}, {codes: all("USDOT"), named: [{code: "USDOT", name: "Department of the Treasury", top: "USDOT", topName: "Department of the Treasury"}],
    remarks: ["On Grants.gov the code USDOT is the Department of the Treasury. For the Department of Transportation, use DOT."]});
  assert.deepEqual(matchAgencies("Treasury", LIST).remarks, []);
});

test("text that names several agencies gives them all", () => {
  assert.deepEqual(matchAgencies("OESE", LIST).named.map(agency => agency.code), ["DOL-OESE", "HHS-OESE"]);
  assert.deepEqual(matchAgencies("KEN", LIST).named.map(agency => agency.code), ["DOS-KEN", "USAID-KEN"]);
  assert.deepEqual(matchAgencies("HHS", LIST).named.map(agency => [agency.code, agency.name]), [["HHS", "Department of Health and Human Services"]]);
});

test("groups by department and by office count what a search for each one finds", () => {
  const counts = new Map(LIST.map(({code}, i) => [code, i + 1]));
  const total = (found: string[]) => found.reduce((sum, code) => sum + counts.get(code)!, 0);
  const departments = byDepartment(counts, LIST);
  for (const {code, name, count} of departments) {
    assert.equal(count, total(codes(code)), code);
    assert.equal(count, total(codes(name)), name);
    assert.ok(!(code in PART_OF), code);
  }
  assert.equal(departments.reduce((sum, group) => sum + group.count, 0), total([...counts.keys(), ...FILED_ELSEWHERE.ED]), "each code is in one department, but Education's under others in two");
  const offices = byOffice(counts, LIST);
  assert.deepEqual(offices.filter(({code, count}) => count !== total(codes(code))), []);
  assert.equal(new Set(offices.map(({codes}) => codes.join())).size, offices.length);
  const parent = (code: string) => offices.find(office => office.code === code)!.part_of;
  assert.deepEqual(["USAID-KEN", "HHS-SAMHS-SAMHSA", "USDOJ-OJP-BJA", "USDOJ-OJP", "PAMS-SC", "USAID", "HHS-NIH11", "DOL-OPE", "HHS-OESE"].map(parent), ["USAID", "HHS-SAMHS", "USDOJ-OJP", "USDOJ", "DOE", null, null, null, null], "an office filed under Labor is not part of Education");
});

test("the Department of Education includes its offices filed under Labor and HHS, which stay under those too (Upward Bound was missed)", () => {
  assert.equal(EDUCATION.length, 6);
  for (const text of ["ED", "Education", "Department of Education", "Department of Education (ED)"]) {
    const match = matchAgencies(text, LIST);
    assert.deepEqual([match.whole, match.named.map(agency => agency.code)], [EDUCATION, ["ED"]], text);
  }
  for (const [text, code] of [["Labor", "DOL-OPE"], ["HHS", "HHS-OESE"], ["DOL-OPE", "DOL-OPE"], ["Office of Postsecondary Education, Department of Labor", "DOL-OPE"]]) assert.ok(codes(text).includes(code), text);
  assert.deepEqual(codes("DOL-OPE"), ["DOL-OPE"]);
  // The offices' older records are under ED itself.
  assert.deepEqual(matchAgencies("OPE", LIST).remarks, ['Older OPE opportunities are filed under the Department of Education itself; to reach them, search agency ED with "Office of Postsecondary Education" in keywords.']);
});

test("words such as grants after an agency are no part of its name (NSF grants gave zero)", () => {
  for (const [text, name] of [["NSF grants", "NSF"], ["USDA grants", "USDA"], ["NIH funding opportunities", "NIH"], ["Department of Education grant programs", "ED"], ["DHS grants", "DHS"], ["VA programs", "VA"], ["Forest Service funding", "USDA-FS"]]) {
    assert.deepEqual(codes(text), codes(name), text);
  }
  // Names that end so are read whole.
  for (const [text, code] of [["Veterans Legacy Grants Program", "VA-VLGP"], ["Office of Justice Programs", "USDOJ-OJP"], ["Department of Justice - Office of Justice Programs", "USDOJ-OJP"], ["Global Programs", "USDA-FAS-GP"]]) {
    assert.deepEqual(codes(text), all(code), text);
  }
});

test("two agencies in one text give both (NIH and NSF gave zero)", () => {
  const union = (...names: string[]) => LIST.map(agency => agency.code).filter(code => names.some(name => codes(name).includes(code)));
  for (const [text, ...names] of [["NIH and NSF", "NIH", "NSF"], ["NSF/NIH", "NIH", "NSF"], ["NIH, CDC", "NIH", "CDC"], ["NIH, CDC, and NSF grants", "NIH", "CDC", "NSF"], ["Department of Education, Department of Labor", "ED", "DOL"],
    ["Department of Labor and Health and Human Services", "DOL", "HHS"], ["Fish and Wildlife Service or the Forest Service", "DOI-FWS", "USDA-FS"], ["State/USDA", "DOS", "USDA"]]) {
    const match = matchAgencies(text, LIST);
    assert.deepEqual([match.whole, match.list, match.unmatched], [union(...names), true, []], text);
  }
  // One within the other: "and" gives all of the wider one, a comma or slash the narrower one.
  assert.deepEqual([codes("HHS and NIH"), codes("HHS/NIH"), codes("NIH, HHS")], [codes("HHS"), codes("NIH"), codes("NIH")]);
  const part = matchAgencies("NIH and Narnia", LIST);
  assert.deepEqual([part.whole, part.list, part.unmatched], [codes("NIH"), true, ["Narnia"]]);
  // A name with "and" or a comma in it is one name.
  for (const {code, name} of LIST) if (name) assert.equal(matchAgencies(name, LIST).list, false, code);
  for (const [, names] of NAMES) for (const name of names) assert.equal(matchAgencies(name, LIST).list, false, name);
});

test("a long list is not matched part by part for seconds", () => {
  const start = performance.now();
  for (const text of ["NIH,".repeat(50), "x y z,".repeat(33), "a and b ".repeat(25)]) matchAgencies(text, LIST);
  assert.ok(performance.now() - start < 3000);
});

test("words that many agencies share match none of them (service gave 32 agencies)", () => {
  for (const text of ["service", "Services", "department", "Federal", "office", "National Institute", "grants", "US"]) {
    const match = matchAgencies(text, LIST);
    assert.deepEqual([match.codes, match.general], [[], true], text);
  }
  assert.deepEqual([matchAgencies("Atlantis", LIST).general, matchAgencies("???", LIST).general], [false, false]);
  assert.deepEqual(matchAgencies("NIH or service", LIST).unmatched, ["service"]);
});

test("other names people use: DHHS and the Veterans Administration (zero before, or another office)", () => {
  assert.deepEqual(codes("DHHS"), codes("HHS"));
  assert.deepEqual(codes("Veterans Administration"), all("VA"));
  assert.deepEqual(codes("Veterans Benefits Administration"), ["VA-OTED"]);
  assert.deepEqual(codes("USGS"), ["DOI-USGS1"]);
});
