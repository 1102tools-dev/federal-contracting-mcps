-- A copy of the current eCFR for the hosted eCFR server (a SQLite file on the
-- origin server). Written by scripts/load_ecfr.py; read by deploy/ecfr/src/tools.ts.
-- Every table is keyed for change-only refreshes: a row is rewritten only when
-- its hash changes.

-- eCFR's titles.json, one row per title, exactly as eCFR sent it (key order
-- kept). Its up_to_date_as_of is the copy's date for that title: the Worker
-- answers from the copy only for that date and forwards every other date live.
CREATE TABLE IF NOT EXISTS titles (
  number INTEGER PRIMARY KEY,
  json TEXT NOT NULL,
  hash TEXT NOT NULL
);

-- Every node of every title's structure tree (title, subtitle, chapter,
-- subchapter, part, subpart, subject_group, section, appendix, hed1).
CREATE TABLE IF NOT EXISTS nodes (
  title INTEGER NOT NULL,
  -- Path below the title, one "type:identifier" step per level, '/' and '%'
  -- in identifiers written %2F and %25; hed1 (no identifier) is "hed1:#<n>"
  -- with n its position among its siblings. The title itself is ''.
  -- A node's descendants are one primary-key range: key > K || '/' AND key < K || '0'.
  key TEXT NOT NULL,
  type TEXT NOT NULL,          -- eCFR's structure type
  identifier TEXT,             -- eCFR's identifier (NULL for hed1)
  -- The structure node as eCFR sent it, key order kept, with "children"
  -- (when present) replaced by true at the same position.
  structure TEXT NOT NULL,
  children TEXT,               -- JSON list of child keys in eCFR's structure order; NULL for leaves
  -- Parsed text of the node's XML DIV: JSON object with keys n, kind
  -- ("section"|"appendix"|_GROUP_KEYS[TYPE]|"division"), unit (_Unit.as_dict()
  -- without always keys; sections/appendices render inline, groups hold own
  -- blocks), optional label (subject groups), divs (child DIV keys in XML
  -- order), and images/pending/unparsed counts. NULL above parts, for hed1,
  -- or when chunked.
  content TEXT,
  chunks INTEGER NOT NULL DEFAULT 0,  -- > 0: content is split over that many chunks rows
  meta TEXT,                   -- the DIV's hierarchy_metadata as parsed JSON, _SUBSTITUTE_DATE_ kept; NULL if none
  -- Bit 1: single-scope request cannot be rebuilt from the copy, so forward
  -- live (nested section DIVs, group with no section/appendix below it, or
  -- XML DIVs that do not align with structure nodes).
  flags INTEGER NOT NULL DEFAULT 0,
  hash TEXT NOT NULL,          -- covers structure, children, content, meta, flags
  PRIMARY KEY (title, key)
);
-- An ordinary rowid table, not WITHOUT ROWID: rows average ~2 KB, which a
-- WITHOUT ROWID b-tree spills to overflow pages. Measured on Title 48: 37 MB
-- instead of 58 MB, for one extra index write per row.
CREATE INDEX IF NOT EXISTS nodes_identifier ON nodes (title, identifier);

-- content longer than one SQL statement the loader writes (STATEMENT_BYTES), in order.
CREATE TABLE IF NOT EXISTS chunks (
  title INTEGER NOT NULL,
  key TEXT NOT NULL,
  seq INTEGER NOT NULL,
  text TEXT NOT NULL,
  PRIMARY KEY (title, key, seq)
) WITHOUT ROWID;

-- Whole documents: agencies.json (as eCFR sent it), in pieces.
CREATE TABLE IF NOT EXISTS docs (
  name TEXT NOT NULL,
  seq INTEGER NOT NULL,
  text TEXT NOT NULL,
  PRIMARY KEY (name, seq)
) WITHOUT ROWID;

-- Loader state (last run, rows written, safety-net rotation, hashes).
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
