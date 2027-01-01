-- The origin server's attachments file and its D1 copy, which src/attachments.ts searches alike.
-- deploy/origin/grants-gov-attachments/sync.py holds these same statements
-- (tests/test_grants_gov_attachments.py compares them) and makes both; the last two tables are in D1 only.
CREATE TABLE files (
  file_id   TEXT PRIMARY KEY,
  chars     INTEGER NOT NULL,
  text      TEXT NOT NULL
);
CREATE TABLE attachments (
  opportunity_id  INTEGER NOT NULL,
  position        INTEGER NOT NULL,
  attachment_id   TEXT NOT NULL,
  source          TEXT NOT NULL,
  folder          TEXT,
  name            TEXT NOT NULL,
  description     TEXT,
  mime            TEXT,
  size_bytes      INTEGER,
  created         TEXT,
  url             TEXT,
  status          TEXT NOT NULL,
  reason          TEXT,
  file_id         TEXT REFERENCES files(file_id),
  chars           INTEGER,
  folder_name       TEXT,     -- Grants.gov's own name for the folder
  created_at        TEXT,     -- created, to the second, UTC
  amendment         INTEGER,  -- the number the description, file name or folder gives
  marked_up         INTEGER NOT NULL DEFAULT 0,  -- 1: named a redline or track changes copy
  announcement_rank INTEGER,  -- 1: the newest posted version of the announcement; NULL: not one, or not certain
  page_state        TEXT,     -- followed pages: expired, archived or replaced, as the page says
  page_state_note   TEXT,
  replaced_by       TEXT,
  replaced_by_url   TEXT,
  updated           TEXT,     -- the day it was last replaced or edited at Grants.gov, when later than created
  updated_at        TEXT,     -- the same, to the second, UTC, whenever Grants.gov gives it
  ocr_pages         INTEGER,  -- pages read from an image; NULL: no text, or a followed page
  PRIMARY KEY (opportunity_id, position)
);
CREATE INDEX attachments_file ON attachments(file_id);
CREATE VIRTUAL TABLE files_fts USING fts5(text, content='files', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2');
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- D1's record of what is there, by a hash of each text and of each opportunity's rows. The Worker never reads these.
CREATE TABLE file_sync (file_id TEXT PRIMARY KEY, hash TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE opportunity_sync (opportunity_id INTEGER PRIMARY KEY, hash TEXT NOT NULL);
