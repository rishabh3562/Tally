-- Migration 011: who owes whom — only what the user RECORDED, never inferred.
-- Idempotent / safe to re-run.
--
-- One signed ledger per person, from the user's point of view:
--   amount > 0  they owe you more   (you paid; their share)      / you paid them back
--   amount < 0  you owe them more   (they paid for you)          / they paid you back
-- Balance with a person = SUM(amount). kind is 'split' (a cost shared) or
-- 'settlement' (money moving between you two to square up).

CREATE TABLE IF NOT EXISTS ledger_entries (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  counterparty_id UUID NOT NULL REFERENCES counterparties(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('split', 'settlement')),
  amount NUMERIC(15, 2) NOT NULL CHECK (amount <> 0),
  transaction_id UUID REFERENCES transactions(id) ON DELETE CASCADE,
  date DATE NOT NULL,
  note TEXT,
  created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ledger_user_cp ON ledger_entries(user_id, counterparty_id);
-- One transaction can't be counted twice against the same person.
CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_tx_cp
  ON ledger_entries(user_id, transaction_id, counterparty_id) WHERE transaction_id IS NOT NULL;

ALTER TABLE ledger_entries ENABLE ROW LEVEL SECURITY;
DO $$ BEGIN
  CREATE POLICY "Users own ledger entries" ON ledger_entries FOR ALL TO authenticated
    USING ((select auth.uid()) = user_id) WITH CHECK ((select auth.uid()) = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
