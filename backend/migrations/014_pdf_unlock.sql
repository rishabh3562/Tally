-- Migration 014: saved details for opening password-protected statements.
-- Idempotent / safe to re-run. Revert with 014_pdf_unlock_down.sql.
--
-- Bank statement passwords are built from personal details (name, date of
-- birth, mobile, customer ID ...). The user saves those once; imports try the
-- passwords they make. The details are a Fernet-encrypted blob (key:
-- PDF_SECRETS_KEY in the backend env, never in the DB), so a database dump
-- alone reveals nothing. `learned` holds only the NAMES of formats that
-- worked and how often — never a password.
--
-- SECURITY: RLS on and NO policies: the public anon key can read or write
-- nothing here. Only the backend (service role) touches it, scoped per user.

CREATE TABLE IF NOT EXISTS pdf_unlock_profiles (
    user_id     UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    ciphertext  TEXT NOT NULL,
    learned     JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE pdf_unlock_profiles ENABLE ROW LEVEL SECURITY;
