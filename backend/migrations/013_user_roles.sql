-- Migration 013: roles / plans (RBAC) for who may use the server's AI keys.
-- Idempotent / safe to re-run. Revert with 013_user_roles_down.sql.
--
-- Model (see app/core/rbac.py, the single source of truth for what a role can do):
--   owner  — NOT stored here. Owners come only from the LLM_OWNER_USER_IDS env
--            var, so no row in this table (and no compromised admin) can mint one,
--            and the owner can never be locked out by a bad row.
--   admin  — may grant/revoke `pro` and `free`; uses the PRO key pool for AI.
--   pro    — may use AI through the PRO key pool (never the owner's keys).
--   free   — the default for anyone without a row: the app works, AI is off.
--
-- A grant may expire (`expires_at`); an expired grant reads as `free`.
-- Every change is appended to `user_role_events` (who, what, when) — never updated.
--
-- SECURITY: the backend reads/writes with the service-role key (bypasses RLS).
-- RLS is ON with a select-own policy only — there are NO insert/update/delete
-- policies, so a signed-in user holding the public anon key cannot grant
-- themselves a role through the Data API. Writes happen only through the
-- owner/admin-gated /api/access endpoints.

CREATE TABLE IF NOT EXISTS user_roles (
    user_id     UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    role        TEXT NOT NULL CHECK (role IN ('admin', 'pro', 'free')),
    granted_by  UUID REFERENCES users(id) ON DELETE SET NULL,
    granted_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ,
    note        TEXT
);

CREATE TABLE IF NOT EXISTS user_role_events (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    old_role    TEXT,
    new_role    TEXT NOT NULL,
    actor_id    UUID REFERENCES users(id) ON DELETE SET NULL,
    expires_at  TIMESTAMPTZ,
    note        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_user_role_events_user ON user_role_events(user_id, created_at DESC);

ALTER TABLE user_roles ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_role_events ENABLE ROW LEVEL SECURITY;

-- Read-only, own row. Deliberately no write policies (see header).
DO $$ BEGIN
  CREATE POLICY "Users read own role" ON user_roles FOR SELECT TO authenticated
    USING ((select auth.uid()) = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
-- user_role_events: RLS on, no policies at all -> invisible to anon/authenticated.
