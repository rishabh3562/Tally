-- Migration 009: alerts — abnormalities Tally raises for the user to read.
-- Run once in the Supabase SQL editor. Idempotent / safe to re-run.
--
-- Built to stay QUIET: every alert has a stable fingerprint (a rescan never
-- raises the same thing twice), only a few new alerts per scan are made visible
-- (the rest are kept, hidden, ranked lower), and "this is normal" suppresses a
-- detector for a subject (a payee or a category) for good.

CREATE TABLE IF NOT EXISTS alerts (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  detector TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  subject_key TEXT,                       -- counterparty key or category name
  severity SMALLINT NOT NULL CHECK (severity BETWEEN 0 AND 100),
  title TEXT NOT NULL,
  body TEXT NOT NULL,                     -- the evidence, in plain words
  amount NUMERIC(15, 2),
  occurred_on DATE,
  transaction_ids UUID[] NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'dismissed', 'resolved')),
  visible BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE (user_id, fingerprint)
);
CREATE INDEX IF NOT EXISTS idx_alerts_user_status ON alerts(user_id, status, visible);

CREATE TABLE IF NOT EXISTS alert_suppressions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  detector TEXT NOT NULL,
  subject_key TEXT NOT NULL,
  created_at TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE (user_id, detector, subject_key)
);

ALTER TABLE alerts ENABLE ROW LEVEL SECURITY;
ALTER TABLE alert_suppressions ENABLE ROW LEVEL SECURITY;
DO $$ BEGIN
  CREATE POLICY "Users own alerts" ON alerts FOR ALL TO authenticated
    USING ((select auth.uid()) = user_id) WITH CHECK ((select auth.uid()) = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
DO $$ BEGIN
  CREATE POLICY "Users own alert suppressions" ON alert_suppressions FOR ALL TO authenticated
    USING ((select auth.uid()) = user_id) WITH CHECK ((select auth.uid()) = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
