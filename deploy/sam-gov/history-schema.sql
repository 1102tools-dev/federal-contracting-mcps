-- SAM.gov hosted edition (history database): archived contract opportunity
-- notices over a rolling 3-year window plus silent in-place revision events.
-- Kept in a separate D1 database (sam-gov-opportunities-history) so active
-- searches on sam-gov-opportunities stay small and fast, and each database
-- keeps its own 10 GB ceiling. Every notice_id lives in either active
-- opportunities or archived_opportunities, never both.
-- Every statement is idempotent.

CREATE TABLE IF NOT EXISTS archived_opportunities (
  rowid INTEGER PRIMARY KEY,
  notice_id TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  solicitation_number TEXT,
  department TEXT,
  cgac TEXT,
  sub_tier TEXT,
  fpds_code TEXT,
  office TEXT,
  aac_code TEXT,
  posted_at TEXT,             -- 'YYYY-MM-DD HH:MM:SS' as published
  posted_date TEXT,           -- 'YYYY-MM-DD'
  notice_type TEXT,           -- current type (Type column)
  base_type TEXT,             -- original type (BaseType column)
  archive_type TEXT,
  archive_date TEXT,          -- 'YYYY-MM-DD'
  archived_on TEXT NOT NULL,  -- 'YYYY-MM-DD' when archived / observed inactive
  set_aside_code TEXT,
  set_aside TEXT,
  response_deadline TEXT,     -- as published, with its UTC offset
  response_deadline_utc TEXT, -- 'YYYY-MM-DDTHH:MM:SSZ' for comparisons
  naics_code TEXT,
  psc_code TEXT,
  pop_street TEXT,
  pop_city TEXT,
  pop_state TEXT,
  pop_zip TEXT,
  pop_country TEXT,
  award_number TEXT,
  award_date TEXT,
  award_amount REAL,
  awardee TEXT,
  primary_contact_title TEXT,
  primary_contact_name TEXT,
  primary_contact_email TEXT,
  primary_contact_phone TEXT,
  primary_contact_fax TEXT,
  secondary_contact_title TEXT,
  secondary_contact_name TEXT,
  secondary_contact_email TEXT,
  secondary_contact_phone TEXT,
  secondary_contact_fax TEXT,
  organization_type TEXT,
  office_state TEXT,
  office_city TEXT,
  office_zip TEXT,
  office_country TEXT,
  additional_info_link TEXT,
  description TEXT,
  is_latest INTEGER NOT NULL DEFAULT 1, -- 0 when a newer active or archived version shares its key
  source_file TEXT NOT NULL,            -- e.g. 'FY2026_archived_opportunities.csv'
  row_hash TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS arch_solicitation ON archived_opportunities(solicitation_number COLLATE NOCASE, is_latest DESC, posted_at DESC);
CREATE INDEX IF NOT EXISTS arch_posted ON archived_opportunities(posted_date DESC, posted_at DESC);
-- Covering index for summaries and counts without reading full descriptions.
CREATE INDEX IF NOT EXISTS arch_facets ON archived_opportunities(is_latest, notice_type, posted_date, department, sub_tier, office, naics_code, psc_code, set_aside_code, pop_state, office_state);
CREATE INDEX IF NOT EXISTS arch_latest_posted ON archived_opportunities(is_latest, posted_date DESC, posted_at DESC, notice_id ASC);
CREATE INDEX IF NOT EXISTS arch_set_aside_posted ON archived_opportunities(is_latest, set_aside_code, posted_date DESC, posted_at DESC, notice_id ASC, department, notice_type, naics_code);
CREATE INDEX IF NOT EXISTS arch_type_posted ON archived_opportunities(is_latest, notice_type, posted_date DESC, posted_at DESC, notice_id ASC, department, set_aside_code, naics_code);
CREATE INDEX IF NOT EXISTS arch_naics_posted ON archived_opportunities(is_latest, naics_code, posted_date DESC, posted_at DESC, notice_id ASC, department, notice_type, set_aside_code);
CREATE INDEX IF NOT EXISTS arch_state_posted ON archived_opportunities(is_latest, office_state, posted_date DESC, posted_at DESC, notice_id ASC, department, notice_type, set_aside_code, naics_code, pop_state, psc_code);
CREATE INDEX IF NOT EXISTS arch_dept_posted ON archived_opportunities(is_latest, department, posted_date DESC, posted_at DESC, notice_id ASC, notice_type, set_aside_code, naics_code, psc_code, office_state, pop_state, sub_tier, office);
CREATE INDEX IF NOT EXISTS arch_deadline_posted ON archived_opportunities(is_latest, substr(response_deadline, 1, 10), posted_date DESC, posted_at DESC, notice_id ASC, department, notice_type, set_aside_code, naics_code, sub_tier, office, psc_code, pop_state, office_state);
CREATE INDEX IF NOT EXISTS arch_rid_facets ON archived_opportunities(rowid, is_latest, posted_date, posted_at, notice_id, notice_type, set_aside_code, naics_code, psc_code, office_state, pop_state, department, sub_tier, office, response_deadline);
CREATE INDEX IF NOT EXISTS arch_subtier_posted ON archived_opportunities(is_latest, sub_tier, posted_date DESC, posted_at DESC, notice_id ASC, department, office, notice_type, set_aside_code, naics_code, psc_code, office_state, pop_state);
CREATE INDEX IF NOT EXISTS arch_pop_state_posted ON archived_opportunities(is_latest, pop_state, posted_date DESC, posted_at DESC, notice_id ASC, department, notice_type, set_aside_code, naics_code, psc_code, office_state);
CREATE INDEX IF NOT EXISTS arch_psc_posted ON archived_opportunities(is_latest, psc_code, posted_date DESC, posted_at DESC, notice_id ASC, department, notice_type, set_aside_code, naics_code, office_state, pop_state);
CREATE INDEX IF NOT EXISTS arch_posted_facets ON archived_opportunities(is_latest, posted_date DESC, posted_at DESC, notice_id ASC, department, notice_type, set_aside_code, naics_code, psc_code, office_state, pop_state);

-- Keyword search over titles and full descriptions (same tokenizer as active FTS5).
CREATE VIRTUAL TABLE IF NOT EXISTS archived_opportunities_fts USING fts5(
  title, description, content='archived_opportunities', content_rowid='rowid', tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS arch_fts_insert AFTER INSERT ON archived_opportunities BEGIN
  INSERT INTO archived_opportunities_fts(rowid, title, description) VALUES (new.rowid, new.title, new.description);
END;
CREATE TRIGGER IF NOT EXISTS arch_fts_delete AFTER DELETE ON archived_opportunities BEGIN
  INSERT INTO archived_opportunities_fts(archived_opportunities_fts, rowid, title, description) VALUES ('delete', old.rowid, old.title, old.description);
END;
CREATE TRIGGER IF NOT EXISTS arch_fts_update AFTER UPDATE ON archived_opportunities BEGIN
  INSERT INTO archived_opportunities_fts(archived_opportunities_fts, rowid, title, description) VALUES ('delete', old.rowid, old.title, old.description);
  INSERT INTO archived_opportunities_fts(rowid, title, description) VALUES (new.rowid, new.title, new.description);
END;

-- In-place modifications to an existing NoticeId (silent deadline slips,
-- set-aside flips, contact updates, award edits, or description changes).
CREATE TABLE IF NOT EXISTS opportunity_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  notice_id TEXT NOT NULL,
  solicitation_number TEXT,
  detected_date TEXT NOT NULL, -- 'YYYY-MM-DD' file_date or posted_date where the edit appeared
  detected_at TEXT NOT NULL,   -- 'YYYY-MM-DDTHH:MM:SSZ'
  department TEXT,
  sub_tier TEXT,
  office TEXT,
  naics_code TEXT,
  changed_fields TEXT NOT NULL, -- JSON array of field names
  old_values TEXT NOT NULL,     -- JSON object of prior field values (non-description fields)
  new_values TEXT NOT NULL,     -- JSON object of new field values (non-description fields)
  description_diff TEXT,        -- unified diff when description changed, else NULL
  UNIQUE(notice_id, detected_date, changed_fields)
);

CREATE INDEX IF NOT EXISTS chg_notice ON opportunity_changes(notice_id, detected_date DESC, id DESC);
CREATE INDEX IF NOT EXISTS chg_solicitation ON opportunity_changes(solicitation_number COLLATE NOCASE, detected_date DESC, id DESC);
CREATE INDEX IF NOT EXISTS chg_detected ON opportunity_changes(detected_date DESC, id DESC, naics_code, department, sub_tier, office);
CREATE INDEX IF NOT EXISTS chg_dept_detected ON opportunity_changes(department, detected_date DESC, id DESC, naics_code, sub_tier, office);
CREATE INDEX IF NOT EXISTS chg_subtier_detected ON opportunity_changes(sub_tier, detected_date DESC, id DESC, naics_code, department, office);
CREATE INDEX IF NOT EXISTS chg_fts_cover ON opportunity_changes(id, detected_date DESC, department, sub_tier, office, naics_code);

CREATE VIRTUAL TABLE IF NOT EXISTS opportunity_changes_fts USING fts5(
  notice_id, solicitation_number, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff,
  content='opportunity_changes', content_rowid='id', tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS chg_fts_insert AFTER INSERT ON opportunity_changes BEGIN
  INSERT INTO opportunity_changes_fts(rowid, notice_id, solicitation_number, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff)
  VALUES (new.id, new.notice_id, new.solicitation_number, new.department, new.sub_tier, new.office, new.naics_code, new.changed_fields, new.old_values, new.new_values, new.description_diff);
END;
CREATE TRIGGER IF NOT EXISTS chg_fts_delete AFTER DELETE ON opportunity_changes BEGIN
  INSERT INTO opportunity_changes_fts(opportunity_changes_fts, rowid, notice_id, solicitation_number, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff)
  VALUES ('delete', old.id, old.notice_id, old.solicitation_number, old.department, old.sub_tier, old.office, old.naics_code, old.changed_fields, old.old_values, old.new_values, old.description_diff);
END;
CREATE TRIGGER IF NOT EXISTS chg_fts_update AFTER UPDATE ON opportunity_changes BEGIN
  INSERT INTO opportunity_changes_fts(opportunity_changes_fts, rowid, notice_id, solicitation_number, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff)
  VALUES ('delete', old.id, old.notice_id, old.solicitation_number, old.department, old.sub_tier, old.office, old.naics_code, old.changed_fields, old.old_values, old.new_values, old.description_diff);
  INSERT INTO opportunity_changes_fts(rowid, notice_id, solicitation_number, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff)
  VALUES (new.id, new.notice_id, new.solicitation_number, new.department, new.sub_tier, new.office, new.naics_code, new.changed_fields, new.old_values, new.new_values, new.description_diff);
END;

-- Bookkeeping read by get_data_status and cache invalidation.
CREATE TABLE IF NOT EXISTS history_status (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
