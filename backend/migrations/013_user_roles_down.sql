-- Reverts 013. Drops the role tables only; everyone falls back to `free`
-- except env-configured owners (LLM_OWNER_USER_IDS), who are unaffected.
DROP TABLE IF EXISTS user_role_events CASCADE;
DROP TABLE IF EXISTS user_roles CASCADE;
