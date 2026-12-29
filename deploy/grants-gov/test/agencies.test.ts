// Agency matching over every agency code and name in Grants.gov's file
// (test/agency-list.json: code, name, top-level code and name).
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {byDepartment, byOffice, matchAgencies, type Agency} from "../src/agencies.ts";
import {FILED_UNDER, NAMES, PART_OF} from "../src/agency-names.ts";

const LIST: Agency[] = (JSON.parse(readFileSync(new URL("agency-list.json", import.meta.url), "utf8")) as [string, string | null, string, string][])
  .map(([code, name, top, topName]) => ({code, name, top, topName}));
const under = (code: string, parent: string) => parent.endsWith("*") ? code.startsWith(parent.slice(0, -1)) : code === parent || code.startsWith(`${parent}-`);
const all = (...parents: string[]) => LIST.map(agency => agency.code).filter(code => parents.some(parent => under(code, parent)));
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
    for (const text of offices.flat()) {
      const match = matchAgencies(text, LIST);
      assert.deepEqual(match.codes, all(...parents), text);
      assert.match(match.remarks[0], /^Grants\.gov files .+ opportunities under this agency, so all of the agency's are included\. To narrow, add ".+" to keywords\.$/);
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
    ["US Department of Education", ["ED"]], ["U.S. Department of Education", ["ED"]], ["United States Department of Education", ["ED"]], ["Education Department", ["ED"]],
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
  assert.deepEqual(matchAgencies("USDOT", LIST), {codes: all("USDOT"), named: [{code: "USDOT", name: "Department of the Treasury", top: "USDOT", topName: "Department of the Treasury"}],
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
  assert.equal(departments.reduce((sum, group) => sum + group.count, 0), total([...counts.keys()]), "each code is in one department");
  const offices = byOffice(counts, LIST);
  assert.deepEqual(offices.filter(({code, count}) => count !== total(codes(code))), []);
  assert.equal(new Set(offices.map(({codes}) => codes.join())).size, offices.length);
  const parent = (code: string) => offices.find(office => office.code === code)!.part_of;
  assert.deepEqual(["USAID-KEN", "HHS-SAMHS-SAMHSA", "USDOJ-OJP-BJA", "USDOJ-OJP", "PAMS-SC", "USAID", "HHS-NIH11"].map(parent), ["USAID", "HHS-SAMHS", "USDOJ-OJP", "USDOJ", "DOE", null, null]);
});
