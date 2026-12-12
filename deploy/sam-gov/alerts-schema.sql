-- SAM.gov Explorer nightly email alerts database (D1: sam-gov-alerts).
-- Kept separate from sam-gov-opportunities so user emails never mix with the
-- public read-only SAM.gov dataset or its nightly bulk refresh.
--
-- This file is the full schema for a fresh database. A database created from
-- an earlier version of this file is brought up to date by
-- alerts-migration-001.sql, -002 and -003, in order.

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
  -- The address with plus-tags (and Gmail dots) removed; the 10-alert cap and
  -- the per-address confirmation budget count on it. See budgetKey().
  budget_key TEXT,
  -- Set by the request that wrote the row last; ties its recorded send to it.
  send_token TEXT,
  UNIQUE(email, filter_hash)
);

CREATE INDEX IF NOT EXISTS idx_alerts_email_status ON alert_subscriptions(email, status);
CREATE INDEX IF NOT EXISTS idx_alerts_status ON alert_subscriptions(status);
-- The nightly run reads active rows in email order.
CREATE INDEX IF NOT EXISTS idx_alerts_run ON alert_subscriptions(status, email, created_at);
CREATE INDEX IF NOT EXISTS idx_alerts_budget_key ON alert_subscriptions(budget_key, status);

-- Deduplicate sent notices per recipient across overlapping alerts and re-posted notices.
CREATE TABLE IF NOT EXISTS alert_sent_notices (
  email TEXT NOT NULL,
  notice_id TEXT NOT NULL,
  sent_at TEXT NOT NULL,
  PRIMARY KEY (email, notice_id)
);

CREATE INDEX IF NOT EXISTS idx_sent_notices_sent_at ON alert_sent_notices(sent_at);

-- One row per confirmation email, written in the same transaction as the
-- alert row, before SES is called (taken back if SES refuses). Enforces the
-- send budget per 24 hours: 1 per budget key and filter, 3 per budget key (10
-- once it has a confirmed alert), 5,000 in total with the last 500 kept for
-- addresses that have a confirmed alert. Rows older than 48 hours are removed
-- by the nightly run.
CREATE TABLE IF NOT EXISTS alert_confirm_sends (
  email TEXT NOT NULL,
  filter_hash TEXT NOT NULL,
  sent_at TEXT NOT NULL,
  budget_key TEXT
);

CREATE INDEX IF NOT EXISTS idx_confirm_sends_email ON alert_confirm_sends(email, sent_at);
CREATE INDEX IF NOT EXISTS idx_confirm_sends_sent_at ON alert_confirm_sends(sent_at);
CREATE INDEX IF NOT EXISTS idx_confirm_sends_budget_key ON alert_confirm_sends(budget_key, sent_at);

-- Confirmation emails per client IP per US Eastern day (100 at most). ip_key
-- is sha256(daily salt + IP); the salt comes from ALERTS_SIGNING_SECRET and
-- the date, so no IP is stored. Rows older than 48 hours are removed nightly.
CREATE TABLE IF NOT EXISTS alert_ip_sends (
  ip_key TEXT NOT NULL,
  sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ip_sends_key ON alert_ip_sends(ip_key, sent_at);
CREATE INDEX IF NOT EXISTS idx_ip_sends_sent_at ON alert_ip_sends(sent_at);

-- Budget keys of addresses that hard-bounced or complained (SES events via
-- SNS). Their alerts are deleted; sign-ups for them get the usual answer and
-- no email.
CREATE TABLE IF NOT EXISTS alert_blocked (
  key TEXT PRIMARY KEY,
  reason TEXT, -- 'bounced' | 'complained'
  at TEXT
);

-- Daily counts for the progress page. `day` is the US Eastern calendar date of
-- the event. Counts only: no addresses, no filter values.
-- Metrics: signups (confirmation emails SES accepted), confirmed, removed
-- (confirmed alerts only), expired (pending alerts never confirmed),
-- refused_cap, bounced, complained, digests, notices, send_errors.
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
