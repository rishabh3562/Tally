-- Migration 007: the ontology layer — who and what the money moves between.
-- Run once in the Supabase SQL editor. Idempotent / safe to re-run.
--
-- A transaction only carries a raw string ("SATHISHREDDYVADICHERLA",
-- "AVENUESUPERMARTSLTD", "OM TRIPATHI"). These tables give those strings a
-- shared meaning that every feature reads from:
--   counterparties        one real-world party per user (a shop, a person, you)
--   counterparty_aliases  every raw spelling that means that party
--   obligations           a recurring commitment to a party (rent, a subscription)
-- Roles and obligations are SUGGESTED from evidence and only become facts when
-- the user confirms them (role_status / status = 'confirmed').

CREATE TABLE IF NOT EXISTS counterparties (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'unknown'
    CHECK (kind IN ('business', 'person', 'self', 'unknown')),
  role TEXT,
  role_status TEXT CHECK (role_status IN ('suggested', 'confirmed', 'dismissed')),
  role_evidence TEXT,
  default_category_id UUID REFERENCES categories(id) ON DELETE SET NULL,
  notes TEXT,
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE (user_id, name)
);
CREATE INDEX IF NOT EXISTS idx_counterparties_user ON counterparties(user_id);

CREATE TABLE IF NOT EXISTS counterparty_aliases (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  counterparty_id UUID NOT NULL REFERENCES counterparties(id) ON DELETE CASCADE,
  alias_key TEXT NOT NULL,          -- normalised (upper-case, alphanumeric only)
  raw_example TEXT,                 -- one raw spelling, for display
  created_at TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE (user_id, alias_key)
);
CREATE INDEX IF NOT EXISTS idx_counterparty_aliases_cp ON counterparty_aliases(counterparty_id);

CREATE TABLE IF NOT EXISTS obligations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  counterparty_id UUID NOT NULL REFERENCES counterparties(id) ON DELETE CASCADE,
  label TEXT NOT NULL,
  expected_amount NUMERIC(15, 2) NOT NULL,
  expected_day SMALLINT CHECK (expected_day BETWEEN 1 AND 31),
  cadence TEXT NOT NULL DEFAULT 'monthly' CHECK (cadence IN ('monthly')),
  category_id UUID REFERENCES categories(id) ON DELETE SET NULL,
  status TEXT NOT NULL DEFAULT 'suggested'
    CHECK (status IN ('suggested', 'confirmed', 'dismissed')),
  evidence TEXT,
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE (user_id, counterparty_id, cadence)
);
CREATE INDEX IF NOT EXISTS idx_obligations_user ON obligations(user_id);

-- RLS to match the rest of the schema. NOTE: the backend uses the service-role
-- key, which bypasses RLS — endpoint-level user_id scoping is what isolates
-- users at runtime. These policies protect any direct client access.
ALTER TABLE counterparties ENABLE ROW LEVEL SECURITY;
ALTER TABLE counterparty_aliases ENABLE ROW LEVEL SECURITY;
ALTER TABLE obligations ENABLE ROW LEVEL SECURITY;

DO $$ BEGIN
  CREATE POLICY "Users own counterparties" ON counterparties FOR ALL TO authenticated
    USING ((select auth.uid()) = user_id) WITH CHECK ((select auth.uid()) = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
DO $$ BEGIN
  CREATE POLICY "Users own counterparty aliases" ON counterparty_aliases FOR ALL TO authenticated
    USING ((select auth.uid()) = user_id) WITH CHECK ((select auth.uid()) = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
DO $$ BEGIN
  CREATE POLICY "Users own obligations" ON obligations FOR ALL TO authenticated
    USING ((select auth.uid()) = user_id) WITH CHECK ((select auth.uid()) = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
