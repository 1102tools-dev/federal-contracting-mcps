-- The origin server's database and its D1 copy. scripts/load_grants_gov.py holds these same statements
-- (tests/test_grants_gov_loader.py compares them) plus the indexes, and makes both; in D1 it adds
-- grant_sync (grant_id, hash), its record of what is there. The Worker never reads that table.
CREATE TABLE grants (
  id INTEGER PRIMARY KEY,            -- OpportunityID
  number TEXT NOT NULL,              -- OpportunityNumber
  title TEXT NOT NULL,
  record_type TEXT NOT NULL,         -- 'synopsis' | 'forecast'
  opportunity_category TEXT,         -- D, M, C, E, O
  opportunity_category_explanation TEXT,
  agency_code TEXT, agency_name TEXT,
  top_agency_code TEXT,              -- part of agency_code before the first dash
  top_agency_name TEXT,              -- from a built-in map in the loader; falls back to the code
  post_date TEXT, close_date TEXT, archive_date TEXT, last_updated TEXT,   -- YYYY-MM-DD or NULL
  close_date_explanation TEXT,
  fiscal_year INTEGER,               -- forecasts
  est_post_date TEXT, est_close_date TEXT, est_close_date_explanation TEXT,
  est_award_date TEXT, est_project_start_date TEXT,
  award_ceiling INTEGER, award_floor INTEGER, total_funding INTEGER, expected_awards INTEGER,
  cost_sharing INTEGER,              -- 1, 0 or NULL
  version TEXT,
  description TEXT,
  eligibility_text TEXT,             -- AdditionalInformationOnEligibility
  category_explanation TEXT,
  contact_text TEXT, contact_email TEXT, contact_email_label TEXT,
  contact_name TEXT, contact_phone TEXT,
  more_info_url TEXT, more_info_text TEXT
);
CREATE TABLE grant_instrument  (grant_id INTEGER NOT NULL, code TEXT NOT NULL, PRIMARY KEY (grant_id, code)) WITHOUT ROWID;
CREATE TABLE grant_category    (grant_id INTEGER NOT NULL, code TEXT NOT NULL, PRIMARY KEY (grant_id, code)) WITHOUT ROWID;
CREATE TABLE grant_eligibility (grant_id INTEGER NOT NULL, code TEXT NOT NULL, PRIMARY KEY (grant_id, code)) WITHOUT ROWID;
CREATE TABLE grant_cfda        (grant_id INTEGER NOT NULL, number TEXT NOT NULL, PRIMARY KEY (grant_id, number)) WITHOUT ROWID;
CREATE TABLE labels (kind TEXT NOT NULL, code TEXT NOT NULL, label TEXT NOT NULL, PRIMARY KEY (kind, code)) WITHOUT ROWID;
  -- kind: instrument | category | eligibility | opportunity_category | top_agency
CREATE VIRTUAL TABLE grants_fts USING fts5(title, description, number, agency_name, cfda,
  content='', contentless_delete=0, tokenize='unicode61 remove_diacritics 2');   -- rowid = grants.id
  -- Whole words as written: src/keywords.ts adds plurals to each query, and knows an older index of word stems when it meets one.
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
  -- keys: file_date (YYYY-MM-DD), loaded_at (ISO UTC), total, current ('1' once a load is complete)
