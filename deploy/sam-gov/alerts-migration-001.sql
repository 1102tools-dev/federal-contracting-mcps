-- Migration 001 for the existing sam-gov-alerts D1 database (created from the
-- first alerts-schema.sql). Apply once, before deploying the worker that
-- expects these columns.
--
-- The first block can be run any number of times. SQLite has no
-- "ADD COLUMN IF NOT EXISTS", so the ALTER statements are last: on a second
-- run the file stops at the first ALTER with "duplicate column name" and
-- everything above it has already been applied again without harm.

-- 1. Repeatable.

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

CREATE INDEX IF NOT EXISTS idx_alerts_run ON alert_subscriptions(status, email, created_at);

-- Watermarks were saved with the JSON quote marks ("2026-12-11").
UPDATE alert_subscriptions SET last_sent_file_date = trim(last_sent_file_date, '"') WHERE last_sent_file_date LIKE '"%';

-- 2. Once only.

ALTER TABLE alert_subscriptions ADD COLUMN send_failures INTEGER DEFAULT 0;
ALTER TABLE alert_runs ADD COLUMN lease_until TEXT;
ALTER TABLE alert_runs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
