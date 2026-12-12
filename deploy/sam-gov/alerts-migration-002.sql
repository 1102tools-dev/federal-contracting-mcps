-- Migration 002 for the sam-gov-alerts D1 database: marks whether a nightly
-- run has handled an alert yet, so the first digest after confirming carries
-- no overlap day. Apply once, before deploying the worker that reads it.
-- Existing alerts start at 0, so each one's next digest uses no overlap day.

ALTER TABLE alert_subscriptions ADD COLUMN first_run_done INTEGER NOT NULL DEFAULT 0;
