-- Migration 010: manual entries and notes. Idempotent / safe to re-run.
-- is_manual: a payment the user typed in (cash, a repayment outside any
-- statement). Never matched by statement dedupe; only these can be edited or
-- deleted wholesale. note: the user's own words, separate from the bank memo.
ALTER TABLE transactions ADD COLUMN IF NOT EXISTS is_manual BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE transactions ADD COLUMN IF NOT EXISTS note TEXT;
