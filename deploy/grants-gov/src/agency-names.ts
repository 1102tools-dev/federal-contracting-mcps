// The names and abbreviations people use for agencies, where they differ from
// what Grants.gov's file has: it cuts names at 50 characters, files some
// agencies under several codes, and gives many offices only their initials.
// agencies.ts reads both sides of this list with the same normalizing, so
// case, dots, "&", "the", "U.S." and plurals need no entries of their own.

/** Codes to search, each with everything under it, and the names that mean them. A code ending in * is a start of a code. */
export const NAMES: [codes: string[], names: string[]][] = [
  // Departments and agencies filed under more than one top-level code, or under one that is not their abbreviation.
  [["HHS", "ARPAH"], ["HHS", "Department of Health and Human Services", "Health and Human Services"]],
  [["DOE", "PAMS"], ["DOE", "Energy", "Department of Energy"]],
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

/** Well-known offices with no code of their own: Grants.gov files their opportunities under the codes given. */
export const FILED_UNDER: [codes: string[], offices: [abbreviation: string, name: string][]][] = [
  [["HHS-NIH11"], [
    ["NCI", "National Cancer Institute"], ["NEI", "National Eye Institute"], ["NHLBI", "National Heart, Lung, and Blood Institute"],
    ["NHGRI", "National Human Genome Research Institute"], ["NIA", "National Institute on Aging"], ["NIAAA", "National Institute on Alcohol Abuse and Alcoholism"],
    ["NIAID", "National Institute of Allergy and Infectious Diseases"], ["NIAMS", "National Institute of Arthritis and Musculoskeletal and Skin Diseases"],
    ["NIBIB", "National Institute of Biomedical Imaging and Bioengineering"], ["NICHD", "Eunice Kennedy Shriver National Institute of Child Health and Human Development"],
    ["NIDCD", "National Institute on Deafness and Other Communication Disorders"], ["NIDCR", "National Institute of Dental and Craniofacial Research"],
    ["NIDDK", "National Institute of Diabetes and Digestive and Kidney Diseases"], ["NIDA", "National Institute on Drug Abuse"],
    ["NIEHS", "National Institute of Environmental Health Sciences"], ["NIGMS", "National Institute of General Medical Sciences"],
    ["NIMH", "National Institute of Mental Health"], ["NIMHD", "National Institute on Minority Health and Health Disparities"],
    ["NINDS", "National Institute of Neurological Disorders and Stroke"], ["NINR", "National Institute of Nursing Research"],
    ["NLM", "National Library of Medicine"], ["FIC", "Fogarty International Center"], ["NCATS", "National Center for Advancing Translational Sciences"],
    ["NCCIH", "National Center for Complementary and Integrative Health"],
  ]],
  [["ED"], [["IES", "Institute of Education Sciences"], ["OSERS", "Office of Special Education and Rehabilitative Services"]]],
  [["DOC-NOAA", "DOC-DOCNOAAERA"], [["NWS", "National Weather Service"], ["NMFS", "National Marine Fisheries Service"]]],
  [["DOD-AMC"], [["ARO", "Army Research Office"], ["ARL", "Army Research Laboratory"]]],
  [["NARA"], [["NHPRC", "National Historical Publications and Records Commission"]]],
];

/** A code that reads as another agency's abbreviation, and what is said about it. */
export const MISREAD: [code: string, remark: string] =
  ["USDOT", "On Grants.gov the code USDOT is the Department of the Treasury. For the Department of Transportation, use DOT."];

/** Agencies whose older records are filed elsewhere, and what is said when one is searched. */
export const REMARKS: Record<string, string> = {
  "DOC-NOAA": "Hundreds of older NOAA opportunities are filed only under the Department of Commerce itself; to reach them, search agency DOC with NOAA in keywords.",
};

/** Top-level codes that belong to another one's department or agency, for counts by agency. */
export const PART_OF: Record<string, string> = {PAMS: "DOE", ARPAH: "HHS", CNCS: "AC"};
