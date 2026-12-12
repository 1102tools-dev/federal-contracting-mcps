-- SAM.gov Explorer nightly email alerts database (D1: sam-gov-alerts).
-- Kept separate from sam-gov-opportunities so user emails never mix with the
-- public read-only SAM.gov dataset or its nightly bulk refresh.
--
-- This file is the full schema for a fresh database. A database created from
-- an earlier version of this file is brought up to date by
-- alerts-migration-001.sql.

CREATE TABLE IF NOT EXISTS alert_subscriptions (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL,
  filter_hash TEXT NOT NULL,
  filters_json TEXT NOT NULL,
  summary TEXT NOT NULL,
  -- 'pending' | 'active'. Unsubscribing deletes the row. ('unsubscribed' rows
  -- from before that change are removed by the nightly run.)
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  confirmed_at TEXT,
  unsubscribed_at TEXT, -- no longer written
  last_sent_file_date TEXT, -- bare YYYY-MM-DD: the SAM.gov file date last handled
  first_run_done INTEGER NOT NULL DEFAULT 0, -- 1 once a nightly run has handled the alert
  last_sent_at TEXT,
  -- Nights in a row the address itself was refused; reset when a send works.
  send_failures INTEGER DEFAULT 0,
  UNIQUE(email, filter_hash)
);

CREATE INDEX IF NOT EXISTS idx_alerts_email_status ON alert_subscriptions(email, status);
CREATE INDEX IF NOT EXISTS idx_alerts_status ON alert_subscriptions(status);
-- The nightly run reads active rows in email order.
CREATE INDEX IF NOT EXISTS idx_alerts_run ON alert_subscriptions(status, email, created_at);

-- Deduplicate sent notices per recipient across overlapping alerts and re-posted notices.
CREATE TABLE IF NOT EXISTS alert_sent_notices (
  email TEXT NOT NULL,
  notice_id TEXT NOT NULL,
  sent_at TEXT NOT NULL,
  PRIMARY KEY (email, notice_id)
);

CREATE INDEX IF NOT EXISTS idx_sent_notices_sent_at ON alert_sent_notices(sent_at);

-- One row per confirmation email SES accepted. Enforces the send budget:
-- 1 per address and filter, 3 per address, 300 in total, per 24 hours.
-- Rows older than 48 hours are removed by the nightly run.
CREATE TABLE IF NOT EXISTS alert_confirm_sends (
  email TEXT NOT NULL,
  filter_hash TEXT NOT NULL,
  sent_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_confirm_sends_email ON alert_confirm_sends(email, sent_at);
CREATE INDEX IF NOT EXISTS idx_confirm_sends_sent_at ON alert_confirm_sends(sent_at);

-- Daily counts for the progress page. `day` is the US Eastern calendar date of
-- the event. Counts only: no addresses, no filter values.
-- Metrics: signups, confirmed, removed, digests, notices, send_errors.
CREATE TABLE IF NOT EXISTS alert_stats (
  day TEXT NOT NULL,
  metric TEXT NOT NULL,
  n INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, metric)
);

-- Track which SAM.gov nightly file_date snapshots have already been processed.
CREATE TABLE IF NOT EXISTS alert_runs (
  file_date TEXT PRIMARY KEY, -- bare YYYY-MM-DD
  started_at TEXT NOT NULL,
  completed_at TEXT, -- NULL while work remains; a later tick resumes
  users_emailed INTEGER NOT NULL DEFAULT 0,
  alerts_matched INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  -- Held by the run working on this file date; a second run that finds an
  -- unexpired lease exits.
  lease_until TEXT,
  -- Passes that ended with errors still open. At 3 the file date is closed.
  attempts INTEGER NOT NULL DEFAULT 0
);
