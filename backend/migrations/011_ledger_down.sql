-- Reverts 011. Drops recorded splits/settlements; transactions are untouched.
DROP TABLE IF EXISTS ledger_entries CASCADE;
