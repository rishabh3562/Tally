-- Reverts migration 009. Drops alerts and suppressions; nothing else is touched.
DROP TABLE IF EXISTS alert_suppressions CASCADE;
DROP TABLE IF EXISTS alerts CASCADE;
