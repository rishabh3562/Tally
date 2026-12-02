-- Reverts 010. Deletes manual entries first (they only exist because of 010).
DELETE FROM transactions WHERE is_manual;
ALTER TABLE transactions DROP COLUMN IF EXISTS note;
ALTER TABLE transactions DROP COLUMN IF EXISTS is_manual;
