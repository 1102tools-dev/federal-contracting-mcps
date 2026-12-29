// The names and abbreviations people use for agencies, where they differ from
// what Grants.gov's file has: it cuts names at 50 characters, files some
// agencies under several codes, and gives many offices only their initials.
// agencies.ts reads both sides of this list with the same normalizing, so
// case, dots, "&", "the", "U.S." and plurals need no entries of their own.

/** Offices of one department that Grants.gov also files under others' codes since 2026. Every opportunity under these codes has an
 * Education assistance listing (84). A search for the department has them; so has one for the department they are filed under. */
export const FILED_ELSEWHERE: Record<string, string[]> = {ED: ["DOL-OCTAE", "DOL-OESE", "DOL-OPE", "HHS-OESE", "HHS-OPE"]};

/** Codes to search, each with everything under it, and the names that mean them. A code ending in * is a start of a code. */
export const NAMES: [codes: string[], names: string[]][] = [
  // Departments and agencies filed under more than one top-level code, or under one that is not their abbreviation.
  [["HHS", "ARPAH"], ["HHS", "DHHS", "Department of Health and Human Services", "Health and Human Services"]],
  [["DOE", "PAMS"], ["DOE", "Energy", "Department of Energy"]],
  [["ED", ...FILED_ELSEWHERE.ED], ["ED", "Education", "Department of Education"]],
  [["VA"], ["VA", "Veterans Affairs", "Department of Veterans Affairs", "Veterans Administration"]],
  [["USDOJ"], ["DOJ", "Justice", "Department of Justice"]],
  [["USDOT"], ["Treasury", "Department of the Treasury"]],
  [["DOD"], ["DOW", "War", "Department of War", "Defense", "Department of Defense"]],
  [["DOS"], ["State", "Department of State"]],
  [["AC", "CNCS"], ["AmeriCorps", "AC", "CNCS", "Corporation for National and Community Service"]],
  [["USAID"], ["AID", "Agency for International Development"]],
  [["USEAC"], ["EAC"]],
  [["WWC"], ["Wilson Center", "Woodrow Wilson International Center for Scholars"]],
  [["NARA"], ["National Archives"]],
  [["ARPAH", "HHS-ARPAH"], ["ARPA-H", "ARPAH", "Advanced Research Projects Agency for Health"]],

  // Health and Human Services
  [["HHS-NIH11"], ["NIH"]],
  [["HHS-SAMHS"], ["SAMHSA", "Substance Abuse and Mental Health Services Administration"]],
  [["HHS-CDC"], ["CDC", "Centers for Disease Control", "Centers for Disease Control and Prevention"]],
  [["HHS-CMS", "HHS-OS-OCIIO"], ["CMS", "Centers for Medicare and Medicaid Services"]],
  [["HHS-OS-OCIIO", "HHS-CMS-CCIIO"], ["CCIIO", "OCIIO", "Center for Consumer Information and Insurance Oversight"]],
  [["HHS-AHRQ"], ["Agency for Healthcare Research and Quality"]],
  [["HHS-ASPR", "HHS-OS-ASPR"], ["ASPR", "Administration for Strategic Preparedness and Response", "Office of the Assistant Secretary for Preparedness and Response"]],
  [["HHS-OS-ASPE"], ["Office of the Assistant Secretary for Planning and Evaluation"]],
  [["HHS-OS-ONC"], ["ASTP", "Office of the National Coordinator for Health Information Technology"]],
  [["HHS-OPHS"], ["OASH"]],
  [["HHS-ACF-ANA"], ["Administration for Native Americans"]],
  [["HHS-ACF-CB"], ["Children's Bureau"]],
  [["HHS-ACF-FYSB"], ["Family and Youth Services Bureau"]],
  [["HHS-ACF-OCC"], ["Office of Child Care"]],
  [["HHS-ACF-OCS"], ["Office of Community Services"]],
  [["HHS-ACF-OCSE", "HHS-ACF-OCSS"], ["OCSE", "OCSS", "Office of Child Support Enforcement", "Office of Child Support Services"]],
  [["HHS-ACF-OFA"], ["Office of Family Assistance"]],
  [["HHS-ACF-OFVPS"], ["Office of Family Violence Prevention and Services"]],
  [["HHS-ACF-OHS"], ["Head Start", "Office of Head Start"]],
  [["HHS-ACF-OHSEPR"], ["Office of Human Services Emergency Preparedness and Response"]],
  [["HHS-ACF-OPRE"], ["Office of Planning, Research, and Evaluation"]],
  [["HHS-ACF-ORR"], ["ORR", "Office of Refugee Resettlement"]],
  [["HHS-ACF-OTIP"], ["Office on Trafficking in Persons"]],
  [["HHS-CDC-ATSDR"], ["Agency for Toxic Substances and Disease Registry"]],
  [["HHS-CDC-CFA"], ["Center for Forecasting and Outbreak Analytics"]],
  [["HHS-CDC-CGH", "HHS-CDC-GHC"], ["Center for Global Health", "Global Health Center"]],
  [["HHS-CDC-CSELS"], ["Center for Surveillance, Epidemiology, and Laboratory Services"]],
  [["HHS-CDC-CSTLTS", "HHS-CDC-OSTLTS"], ["Center for State, Tribal, Local, and Territorial Support", "Office for State, Tribal, Local and Territorial Support"]],
  [["HHS-CDC-NCBDDD"], ["National Center on Birth Defects and Developmental Disabilities"]],
  [["HHS-CDC-NCCDPHP"], ["National Center for Chronic Disease Prevention and Health Promotion"]],
  [["HHS-CDC-NCEH"], ["National Center for Environmental Health"]],
  [["HHS-CDC-NCEZID"], ["National Center for Emerging and Zoonotic Infectious Diseases"]],
  [["HHS-CDC-NCHHSTP"], ["National Center for HIV, Viral Hepatitis, STD, and TB Prevention", "National Center for HIV/AIDS, Viral Hepatitis, STD, and TB Prevention"]],
  [["HHS-CDC-NCHS"], ["National Center for Health Statistics"]],
  [["HHS-CDC-NCIPC"], ["National Center for Injury Prevention and Control"]],
  [["HHS-CDC-NCIRD"], ["National Center for Immunization and Respiratory Diseases"]],
  [["HHS-CDC-NIOSH"], ["National Institute for Occupational Safety and Health"]],
  [["HHS-CDC-OPHPR"], ["Office of Public Health Preparedness and Response"]],
  [["HHS-CDC-ORR"], ["Office of Readiness and Response"]],
  [["HHS-CDC-PHIC"], ["Public Health Infrastructure Center"]],

  // Agriculture
  [["USDA-NIFA"], ["NIFA"]],
  [["USDA-CSREE"], ["Cooperative State Research, Education, and Extension Service"]],
  [["USDA-RBCS"], ["RBS"]],
  [["USDA-RUS"], ["RUS"]],
  [["USDA-RBCS", "USDA-RHS", "USDA-RUS"], ["Rural Development", "USDA Rural Development"]],
  [["USDA-USDAERS"], ["ERS"]],
  [["USDA-FS"], ["USFS"]],

  // Commerce
  [["DOC-NOAA", "DOC-DOCNOAAERA"], ["NOAA", "National Oceanic and Atmospheric Administration"]],
  [["DOC-NIST", "DOC-DOCNISTERA"], ["NIST", "National Institute of Standards and Technology"]],
  [["DOC-NTIA"], ["National Telecommunications and Information Administration"]],
  [["DOC-ITA"], ["ITA"]],

  // Defense
  [["DOD-AMC", "DOD-ASMDC", "DOD-COE"], ["Army", "Department of the Army"]],
  [["DOD-ONR"], ["Navy", "Department of the Navy"]],
  [["DOD-AF347CS", "DOD-AFMC", "DOD-AFOSR", "DOD-AFRL", "DOD-USAFA"], ["Air Force", "USAF", "Department of the Air Force"]],
  [["DOD-AFMC"], ["Air Force Materiel Command"]],
  [["DOD-AFRL"], ["Air Force Research Laboratory"]],
  [["DOD-AMC"], ["Army Materiel Command"]],
  [["DOD-AMC-ACC*"], ["ACC", "Army Contracting Command"]],
  [["DOD-ASMDC"], ["SMDC", "Space and Missile Defense Command", "Army Space and Missile Defense Command"]],
  [["DOD-COE"], ["USACE", "Corps of Engineers", "Army Corps of Engineers"]],
  [["DOD-COE-CEERDCERL"], ["CERL", "Construction Engineering Research Laboratory"]],
  [["DOD-DHA", "DOD-AMRAA"], ["DHA", "Defense Health Agency"]],
  [["DOD-AMRAA"], ["USAMRAA", "CDMRP", "Congressionally Directed Medical Research Programs", "Army Medical Research Acquisition Activity"]],
  [["DOD-DODEA"], ["Department of Defense Education Activity"]],
  [["DOD-MDA"], ["MDA"]],
  [["DOD-NGIA"], ["NGA"]],
  [["DOD-OEA"], ["OLDCC", "Office of Economic Adjustment"]],
  [["DOD-ONR-AIR"], ["Naval Air Systems Command"]],
  [["DOD-ONR-FAC"], ["NAVFAC", "Naval Facilities Engineering Command", "Naval Facilities Engineering Systems Command"]],
  [["DOD-ONR-MED"], ["NMLC"]],
  [["DOD-ONR-SEA*"], ["NAVSEA", "Naval Sea Systems Command"]],
  [["DOD-ONR-SEA-CRANE", "DOD-ONR-SEA-N00178", "DOD-ONR-SEA-NSWCIH", "DOD-ONR-SEA-NSWFCRD"], ["NSWC", "Naval Surface Warfare Center"]],
  [["DOD-ONR-SEA-N00253"], ["NUWC", "Naval Undersea Warfare Center"]],
  [["DOD-ONR-SUP"], ["NAVSUP"]],
  [["DOD-ONR-NIWCPAC"], ["NIWC Pacific"]],
  [["DOD-ONR-SPAWAR"], ["Space and Naval Warfare Systems Command"]],
  [["DOD-USUHS"], ["Uniformed Services University", "Uniformed Services University of the Health Sciences"]],

  // Energy
  [["PAMS-SC"], ["SC", "PAMS", "Office of Science", "DOE Office of Science"]],
  [["DOE-ARPAE"], ["ARPA-E"]],
  [["DOE-EMCBC"], ["Environmental Management Consolidated Business Center"]],
  [["DOE-ID"], ["Idaho Operations Office"]],
  [["DOE-NNSA"], ["National Nuclear Security Administration"]],
  [["DOE-RL"], ["Richland Operations Office"]],

  // Homeland Security
  [["DHS-DHS"], ["FEMA", "Federal Emergency Management Agency"]],
  [["DHS-USCG"], ["USCG"]],

  // Interior
  [["DOI-BOEM", "DOI-MMS"], ["BOEM", "Bureau of Ocean Energy Management"]],
  [["DOI-MMS"], ["MMS", "Minerals Management Service"]],
  [["DOI-BOR"], ["USBR"]],
  [["DOI-FWS"], ["USFWS"]],
  [["DOI-OSM"], ["OSMRE", "Office of Surface Mining Reclamation and Enforcement"]],

  // Justice
  [["USDOJ-BOP"], ["Bureau of Prisons", "Federal Bureau of Prisons"]],
  [["USDOJ-BOP-NIC"], ["NIC"]],
  [["USDOJ-COPS", "USDOJ-OJP-COPS"], ["COPS", "COPS Office", "Office of Community Oriented Policing Services"]],
  [["USDOJ-OJP-SMART"], ["Office of Sex Offender Sentencing, Monitoring, Apprehending, Registering, and Tracking"]],

  // Labor
  [["DOL-OASAM"], ["Office of the Assistant Secretary for Administration and Management"]],

  // State
  [["DOS-CSO"], ["CSO", "Bureau of Conflict and Stabilization Operations"]],
  [["DOS-GTIP"], ["JTIP", "TIP Office", "Office to Monitor and Combat Trafficking in Persons"]],
  [["DOS-INL"], ["Bureau of International Narcotics and Law Enforcement Affairs"]],
  [["DOS-OES"], ["Bureau of Oceans and International Environmental and Scientific Affairs"]],
  [["DOS-PMWRA"], ["Office of Weapons Removal and Abatement"]],
  [["DOS-SA"], ["SCA"]],
  [["DOS-SBUR-SCT", "DOS-SCT"], ["Bureau of Counterterrorism and Countering Violent Extremism"]],
  [["DOS-SBUR-SGWI", "DOS-SGWI"], ["Office of Global Women's Issues"]],

  // Transportation
  [["DOT"], ["DOT", "Transportation", "Department of Transportation"]],
  [["DOT-FTA", "DOT-FTA - TPM"], ["FTA", "Federal Transit Administration"]],
  [["DOT-FRA"], ["FRA"]],
  [["DOT-MA"], ["MARAD"]],
  [["DOT-OSDBU", "DOT-OST OSDBU"], ["OSDBU", "DOT OSDBU"]],
  [["DOT-PHMSA"], ["PHMSA", "Pipeline and Hazardous Materials Safety Administration"]],

  // Treasury
  [["USDOT-CDFI"], ["CDFI Fund", "Community Development Financial Institutions Fund"]],
  [["USDOT-GCR"], ["Office of Gulf Coast Restoration", "RESTORE Act"]],
  [["USDOT-DO-SIPPRA"], ["Social Impact Partnerships to Pay for Results Act"]],

  // Veterans Affairs, NASA
  [["VA-NCA", "VA-NCAC"], ["NCA", "National Cemetery Administration"]],
  [["NASA-GRC"], ["GRC"]],
];

export interface Office {
  short: string;
  name: string;
  /** Other ways its name is written. */
  also?: string[];
  /** Assistance listings that are this office's alone, checked against the opportunities that have only one listing. */
  listings?: string[];
}

/** Well-known offices with no code of their own. Grants.gov files their opportunities under the codes given, so
 * those that name the office, or have one of its listings, are the ones to find. "*" is every code. */
export const FILED_UNDER: [codes: string[], offices: Office[]][] = [
  [["HHS-NIH11"], [
    {short: "NCI", name: "National Cancer Institute", listings: ["93.393", "93.394", "93.395", "93.396", "93.397", "93.398", "93.399"]},
    {short: "NEI", name: "National Eye Institute", listings: ["93.867"]},
    {short: "NHLBI", name: "National Heart, Lung, and Blood Institute", listings: ["93.837", "93.838", "93.839", "93.840"]},
    {short: "NHGRI", name: "National Human Genome Research Institute", listings: ["93.172"]},
    {short: "NIA", name: "National Institute on Aging", listings: ["93.866"]},
    {short: "NIAAA", name: "National Institute on Alcohol Abuse and Alcoholism", listings: ["93.273", "93.891"]},
    {short: "NIAID", name: "National Institute of Allergy and Infectious Diseases", listings: ["93.855", "93.856"]},
    {short: "NIAMS", name: "National Institute of Arthritis and Musculoskeletal and Skin Diseases", listings: ["93.846"]},
    {short: "NIBIB", name: "National Institute of Biomedical Imaging and Bioengineering", listings: ["93.286"]},
    {short: "NICHD", name: "National Institute of Child Health and Human Development", also: ["Eunice Kennedy Shriver National Institute of Child Health and Human Development"], listings: ["93.865"]},
    {short: "NIDCD", name: "National Institute on Deafness and Other Communication Disorders", listings: ["93.173"]},
    {short: "NIDCR", name: "National Institute of Dental and Craniofacial Research", listings: ["93.121"]},
    {short: "NIDDK", name: "National Institute of Diabetes and Digestive and Kidney Diseases", listings: ["93.847", "93.849"]},
    {short: "NIDA", name: "National Institute on Drug Abuse", also: ["National Institute of Drug Abuse"], listings: ["93.279"]},
    {short: "NIEHS", name: "National Institute of Environmental Health Sciences", listings: ["93.113", "93.142", "93.143"]},
    {short: "NIGMS", name: "National Institute of General Medical Sciences", listings: ["93.859"]},
    {short: "NIMH", name: "National Institute of Mental Health", listings: ["93.242"]},
    {short: "NIMHD", name: "National Institute on Minority Health and Health Disparities", listings: ["93.307"]},
    {short: "NINDS", name: "National Institute of Neurological Disorders and Stroke", listings: ["93.853"]},
    {short: "NINR", name: "National Institute of Nursing Research", listings: ["93.361"]},
    {short: "NLM", name: "National Library of Medicine", listings: ["93.879"]},
    {short: "FIC", name: "Fogarty International Center", listings: ["93.989"]},
    {short: "NCATS", name: "National Center for Advancing Translational Sciences", listings: ["93.350"]},
    {short: "NCCIH", name: "National Center for Complementary and Integrative Health", listings: ["93.213"]},
  ]],
  [["HHS-OPHS"], [{short: "OMH", name: "Office of Minority Health"}]],
  [["HHS-ACL", "ED"], [{short: "NIDILRR", name: "National Institute on Disability, Independent Living, and Rehabilitation Research"}]],
  [["ED"], [{short: "IES", name: "Institute of Education Sciences"}, {short: "OSERS", name: "Office of Special Education and Rehabilitative Services"}]],
  [["DOE-GFO", "DOE-NETL", "DOE-01"], [{short: "EERE", name: "Office of Energy Efficiency and Renewable Energy", also: ["Energy Efficiency and Renewable Energy"]}]],
  [["DOC-NOAA", "DOC-DOCNOAAERA"], [{short: "NWS", name: "National Weather Service"}, {short: "NMFS", name: "National Marine Fisheries Service"}]],
  [["DOD-AMC"], [{short: "ARO", name: "Army Research Office"}, {short: "ARL", name: "Army Research Laboratory"}]],
  [["NARA"], [{short: "NHPRC", name: "National Historical Publications and Records Commission"}]],
  // A network of many agencies and universities.
  [["*"], [{short: "CESU", name: "Cooperative Ecosystem Studies Units", also: ["CESUs", "Cooperative Ecosystem Studies Unit", "Cooperative Ecosystem Studies"]}]],
];

/** Words that many agencies have in their names. Text of these alone names none of them. */
export const GENERAL = new Set(("administration agency agencies branch bureau center command commission corporation council department directorate division federal "
  + "foundation government institute institutes national office offices program programs service services").split(" "));

/** A code that reads as another agency's abbreviation, and what is said about it. */
export const MISREAD: [code: string, remark: string] =
  ["USDOT", "On Grants.gov the code USDOT is the Department of the Treasury. For the Department of Transportation, use DOT."];

/** Agencies whose older records are filed elsewhere, and what is said when one is searched. */
export const REMARKS: Record<string, string> = {
  "DOC-NOAA": "Hundreds of older NOAA opportunities are filed only under the Department of Commerce itself; to reach them, search agency DOC with NOAA in keywords.",
  ...Object.fromEntries([["OCTAE", "Office of Career, Technical, and Adult Education"], ["OESE", "Office of Elementary and Secondary Education"], ["OPE", "Office of Postsecondary Education"]]
    .flatMap(([short, name]) => ["DOL", "HHS"].map(top => [`${top}-${short}`, `Older ${short} opportunities are filed under the Department of Education itself; to reach them, search agency ED with "${name}" in keywords.`]))),
};

/** Top-level codes that belong to another one's department or agency, for counts by agency. */
export const PART_OF: Record<string, string> = {PAMS: "DOE", ARPAH: "HHS", CNCS: "AC"};
