-- Migration 008: turn on RLS for the chat tables.
-- Run once in the Supabase SQL editor. Idempotent / safe to re-run.
--
-- 003 (chat_traces) and 004 (chat_messages) created both tables in `public`
-- without RLS, so anyone holding the anon key — which ships to every browser —
-- could read every user's chat history and tool traces through the Data API
-- (verified: GET /rest/v1/chat_messages with only the anon key returned rows).
--
-- The backend reads and writes these tables with the service-role key, which
-- bypasses RLS, and the frontend never queries them directly, so enabling RLS
-- closes the hole without changing app behaviour. Owner-only policies keep a
-- signed-in user able to read their own rows if a client ever needs to.
--
-- Revert (re-opens the hole): ALTER TABLE chat_messages DISABLE ROW LEVEL SECURITY;
--                             ALTER TABLE chat_traces  DISABLE ROW LEVEL SECURITY;

ALTER TABLE chat_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE chat_traces ENABLE ROW LEVEL SECURITY;

DO $$ BEGIN
  CREATE POLICY "Users own chat messages" ON chat_messages FOR ALL TO authenticated
    USING ((select auth.uid()) = user_id) WITH CHECK ((select auth.uid()) = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
DO $$ BEGIN
  CREATE POLICY "Users own chat traces" ON chat_traces FOR ALL TO authenticated
    USING ((select auth.uid()) = user_id) WITH CHECK ((select auth.uid()) = user_id);
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;
