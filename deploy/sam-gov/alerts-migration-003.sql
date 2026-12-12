-- Migration 003 for the sam-gov-alerts D1 database: address budget keys,
-- per-IP daily confirmation budgets, one-request send tokens, and the
-- bounce/complaint block list. Apply once, before deploying the worker that
-- uses them.
--
-- The CREATE statements can run any number of times. The ALTER statements
-- follow them, and the backfill comes last because it needs the new columns:
-- on a second run the file stops at the first ALTER with "duplicate column
-- name", and everything after it already ran the first time (the backfill
-- itself is also safe to repeat).

-- 1. Repeatable.

-- Confirmation emails per client IP per US Eastern day. ip_key is
-- sha256(daily salt + IP); the salt comes from ALERTS_SIGNING_SECRET and the
-- date, so no IP is stored. Rows older than 48 hours are removed nightly.
CREATE TABLE IF NOT EXISTS alert_ip_sends (
  ip_key TEXT NOT NULL,
  sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ip_sends_key ON alert_ip_sends(ip_key, sent_at);
CREATE INDEX IF NOT EXISTS idx_ip_sends_sent_at ON alert_ip_sends(sent_at);

-- Budget keys of addresses that hard-bounced or complained. Sign-ups for
-- them get the usual answer and no email.
CREATE TABLE IF NOT EXISTS alert_blocked (
  key TEXT PRIMARY KEY,
  reason TEXT,
  at TEXT
);

-- 2. Once only.

ALTER TABLE alert_subscriptions ADD COLUMN budget_key TEXT;
ALTER TABLE alert_subscriptions ADD COLUMN send_token TEXT;
ALTER TABLE alert_confirm_sends ADD COLUMN budget_key TEXT;

CREATE INDEX IF NOT EXISTS idx_alerts_budget_key ON alert_subscriptions(budget_key, status);
CREATE INDEX IF NOT EXISTS idx_confirm_sends_budget_key ON alert_confirm_sends(budget_key, sent_at);

-- Backfill: the same rule as budgetKey() in src/alerts.ts. Lower case; drop
-- "+tag" from the local part; googlemail.com -> gmail.com; Gmail drops dots.
UPDATE alert_subscriptions SET budget_key = lower(email) WHERE budget_key IS NULL;
UPDATE alert_subscriptions SET budget_key = substr(budget_key, 1, instr(budget_key, '+') - 1) || substr(budget_key, instr(budget_key, '@'))
  WHERE instr(budget_key, '+') > 1 AND instr(budget_key, '+') < instr(budget_key, '@');
UPDATE alert_subscriptions SET budget_key = substr(budget_key, 1, instr(budget_key, '@') - 1) || '@gmail.com' WHERE budget_key LIKE '%@googlemail.com';
UPDATE alert_subscriptions SET budget_key = replace(substr(budget_key, 1, instr(budget_key, '@') - 1), '.', '') || '@gmail.com' WHERE budget_key LIKE '%@gmail.com';

UPDATE alert_confirm_sends SET budget_key = lower(email) WHERE budget_key IS NULL;
UPDATE alert_confirm_sends SET budget_key = substr(budget_key, 1, instr(budget_key, '+') - 1) || substr(budget_key, instr(budget_key, '@'))
  WHERE instr(budget_key, '+') > 1 AND instr(budget_key, '+') < instr(budget_key, '@');
UPDATE alert_confirm_sends SET budget_key = substr(budget_key, 1, instr(budget_key, '@') - 1) || '@gmail.com' WHERE budget_key LIKE '%@googlemail.com';
UPDATE alert_confirm_sends SET budget_key = replace(substr(budget_key, 1, instr(budget_key, '@') - 1), '.', '') || '@gmail.com' WHERE budget_key LIKE '%@gmail.com';
