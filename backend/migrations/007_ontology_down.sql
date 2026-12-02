-- Reverts migration 007. Drops the ontology tables and everything in them;
-- transactions, categories and learning_records are not touched.
DROP TABLE IF EXISTS obligations CASCADE;
DROP TABLE IF EXISTS counterparty_aliases CASCADE;
DROP TABLE IF EXISTS counterparties CASCADE;
