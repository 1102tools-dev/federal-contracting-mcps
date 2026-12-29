// A small Grants.gov database built from schema.sql: hand-made records around
// TODAY that cover both record types, every status at its date boundary,
// several listed values and missing fields.
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";

export const TODAY = "2026-12-29";
/** Noon US Eastern on TODAY. */
export const NOON = Date.parse("2026-12-29T17:00:00Z");

interface Grant {
  id: number;
  number: string;
  title: string;
  instruments?: string[];
  categories?: string[];
  eligibility?: string[];
  cfda?: string[];
  [column: string]: unknown;
}

const NIH = {agency_code: "HHS-NIH11", agency_name: "National Institutes of Health", top_agency_code: "HHS", top_agency_name: "Department of Health and Human Services"};
const FDA = {...NIH, agency_code: "HHS-FDA", agency_name: "Food and Drug Administration"};
const DOE = {agency_code: "DOE", agency_name: "Department of Energy", top_agency_code: "DOE", top_agency_name: "Department of Energy"};
const GFO = {...DOE, agency_code: "DOE-GFO", agency_name: "Golden Field Office"};
const SCIENCE = {agency_code: "PAMS-SC", agency_name: "Office of Science", top_agency_code: "PAMS", top_agency_name: "Department of Energy - Office of Science"};
const OCEAN = {agency_code: "DOI-BOEM", agency_name: "Bureau of Ocean Energy Management", top_agency_code: "DOI", top_agency_name: "Department of the Interior"};

export const GRANTS: Grant[] = [
  {id: 101, number: "PAR-26-001", title: "Rural mental health research", ...NIH, post_date: "2026-11-01", close_date: TODAY, archive_date: "2027-01-28",
    last_updated: "2026-11-02", award_ceiling: 500000, award_floor: 100000, total_funding: 5000000, expected_awards: 10, cost_sharing: 0, version: "Synopsis 2",
    opportunity_category: "D", description: "Studies of schools and clinics in rural counties.", eligibility_text: "Foreign institutions may apply.",
    contact_text: "Program office", contact_email: "grants@example.gov", contact_email_label: "Help desk", contact_name: null, contact_phone: null,
    more_info_url: "https://example.gov/par-26-001", more_info_text: "Full announcement",
    instruments: ["G"], categories: ["HL", "ED"], eligibility: ["06", "20", "12"], cfda: ["93.242", "93.103"]},
  {id: 102, number: "PAR-26-002", title: "Cancer research centers", ...NIH, post_date: "2026-12-01", close_date: "2027-02-01", archive_date: "2027-03-01",
    award_ceiling: 2000000, cost_sharing: 0, opportunity_category: "D", description: "Centers for cancer research.", instruments: ["G", "CA"], categories: ["HL"], eligibility: ["06"], cfda: ["93.397"]},
  {id: 103, number: "FDA-26-010", title: "Food safety laboratories", ...FDA, post_date: "2026-10-01", close_date: null, close_date_explanation: "Accepted at any time.", archive_date: null,
    award_ceiling: 0, cost_sharing: 1, opportunity_category: "O", opportunity_category_explanation: "Standing announcement", description: "Laboratory accreditation, COVID-19 included.",
    instruments: ["CA"], categories: ["HL", "FN"], eligibility: ["99"], cfda: ["93.103"]},
  {id: 104, number: "DE-FOA-0009001", title: "Solar manufacturing", ...GFO, post_date: "2026-12-15", close_date: "2027-01-10", archive_date: TODAY,
    award_ceiling: 25000000, cost_sharing: 1, opportunity_category: "D", description: "Panels and inverters.", instruments: ["CA"], categories: ["EN"], eligibility: ["22", "23"], cfda: ["81.087"]},
  {id: 105, number: "FC-27-01", title: "Planned school health program", record_type: "forecast", ...FDA, post_date: "2026-12-20", archive_date: null,
    est_post_date: "2027-02-01", est_close_date: "2027-04-01", est_close_date_explanation: "By 5 p.m.", est_award_date: "2027-08-01", est_project_start_date: "2027-09-01", fiscal_year: 2027,
    award_ceiling: 300000, cost_sharing: 0, version: "Forecast 1", opportunity_category: "D", description: "A planned program.", instruments: ["G"], categories: ["HL"], eligibility: ["23"], cfda: ["93.103"]},
  {id: 106, number: "FC-27-02", title: "Planned grid study", record_type: "forecast", ...DOE, post_date: "2026-09-01", archive_date: "2027-09-01", cost_sharing: null,
    description: "Grid study.", instruments: ["G"], categories: ["EN"], eligibility: ["06"], cfda: []},
  {id: 107, number: "DE-FOA-0008000", title: "Wind turbine testing", ...DOE, post_date: "2026-06-01", close_date: "2026-12-28", archive_date: "2027-01-27",
    award_ceiling: 1000000, cost_sharing: 1, opportunity_category: "D", description: "Turbine testing.", instruments: ["G"], categories: ["EN"], eligibility: ["25"], cfda: ["81.087"]},
  {id: 108, number: "SC-25-01", title: "Particle physics research", ...SCIENCE, post_date: "2025-03-01", close_date: "2025-06-01", archive_date: "2026-12-28",
    award_ceiling: 750000, cost_sharing: 0, opportunity_category: "D", description: "Accelerators.", instruments: ["G"], categories: ["ST"], eligibility: ["06"], cfda: ["81.049"]},
  {id: 109, number: "M20-OCEAN", title: "Ocean energy survey", ...OCEAN, post_date: "2020-03-01", close_date: "2020-06-01", archive_date: "2020-07-01",
    award_ceiling: null, cost_sharing: 0, opportunity_category: "C", description: "Survey of offshore sites.", instruments: ["CA"], categories: ["NR", "ST"], eligibility: ["06", "99"], cfda: ["15.423"]},
  // A forecast whose archive date has passed, and a record with no agency.
  {id: 110, number: "FC-19-09", title: "Old forecast", record_type: "forecast", ...NIH, post_date: "2019-01-05", archive_date: "2019-12-01", est_close_date: "2019-06-01",
    cost_sharing: 0, description: "Never posted.", instruments: ["G"], categories: ["HL"], eligibility: ["06"], cfda: ["93.242"]},
  {id: 111, number: "DUP-1", title: "Shared number, first", agency_code: null, agency_name: null, post_date: "2010-01-01", close_date: "2010-02-01", archive_date: "2010-03-01",
    description: null, instruments: ["O"], categories: ["O"], eligibility: ["25"], cfda: []},
  {id: 112, number: "dup-1", title: "Shared number, second", ...OCEAN, post_date: "2011-01-01", close_date: "2011-02-01", archive_date: "2011-03-01",
    description: "Second.", instruments: ["O"], categories: ["O"], eligibility: ["25"], cfda: ["15.423"]},
];

const LABELS: Record<string, Record<string, string>> = {
  instrument: {G: "Grant", CA: "Cooperative Agreement", PC: "Procurement Contract", O: "Other"},
  category: {HL: "Health", ED: "Education", FN: "Food and Nutrition", EN: "Energy", ST: "Science and Technology and other Research and Development", NR: "Natural Resources", O: "Other"},
  eligibility: {"06": "Public and State controlled institutions of higher education", "20": "Private institutions of higher education",
    "12": "Nonprofits having a 501(c)(3) status with the IRS, other than institutions of higher education", "22": "For profit organizations other than small businesses",
    "23": "Small businesses", "25": "Others (see the additional information on eligibility)", "99": "Unrestricted (open to any type of entity, subject to the additional information on eligibility)"},
  opportunity_category: {D: "Discretionary", M: "Mandatory", C: "Continuation", E: "Earmark", O: "Other"},
  top_agency: {HHS: "Department of Health and Human Services", DOE: "Department of Energy", PAMS: "Department of Energy - Office of Science", DOI: "Department of the Interior"},
};
const SIDES: [string, string, string][] = [["grant_instrument", "code", "instruments"], ["grant_category", "code", "categories"], ["grant_eligibility", "code", "eligibility"], ["grant_cfda", "number", "cfda"]];

export function addGrant(db: DatabaseSync, grant: Grant): void {
  const {instruments: _i, categories: _c, eligibility: _e, cfda, ...columns} = {record_type: "synopsis", ...grant};
  const names = Object.keys(columns);
  db.prepare(`INSERT INTO grants (${names.join(", ")}) VALUES (${names.map(() => "?").join(", ")})`).run(...(Object.values(columns) as any[]));
  for (const [table, column, key] of SIDES) {
    for (const value of (grant[key] as string[] | undefined) ?? []) db.prepare(`INSERT INTO ${table} (grant_id, ${column}) VALUES (?, ?)`).run(grant.id, value);
  }
  db.prepare("INSERT INTO grants_fts (rowid, title, description, number, agency_name, cfda) VALUES (?, ?, ?, ?, ?, ?)")
    .run(grant.id, grant.title, (grant.description ?? null) as string | null, grant.number, (grant.agency_name ?? null) as string | null, (cfda ?? []).join(" "));
}

/** The database at `path` (in memory by default), as one finished load. */
export function buildDatabase(path = ":memory:"): DatabaseSync {
  const db = new DatabaseSync(path);
  db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  for (const grant of GRANTS) addGrant(db, grant);
  for (const [kind, labels] of Object.entries(LABELS)) {
    for (const [code, label] of Object.entries(labels)) db.prepare("INSERT INTO labels VALUES (?, ?, ?)").run(kind, code, label);
  }
  for (const [key, value] of [["file_date", TODAY], ["loaded_at", "2026-12-29T11:00:00Z"], ["total", String(GRANTS.length)], ["current", "1"]]) {
    db.prepare("INSERT INTO meta VALUES (?, ?)").run(key, value);
  }
  return db;
}
