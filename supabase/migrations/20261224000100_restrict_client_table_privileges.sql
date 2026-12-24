-- Restrict client table privileges without changing row-level policies.
-- Prepared for review only: do not apply to the live Lovable-managed database
-- until the application paths and a recoverable backup have been verified.
--
-- RLS does not protect against TRUNCATE, and anon currently has direct CRUD
-- grants on several tables despite having no anon-scoped row policies.
-- Authenticated keeps row-scoped CRUD, but loses table-wide/DDL-adjacent
-- privileges that are not needed by the browser client.

BEGIN;

-- Anonymous requests must not access application tables directly.
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM anon;

-- Authenticated requests retain SELECT/INSERT/UPDATE/DELETE, subject to RLS.
-- Remove privileges that bypass row-level controls or permit schema-level
-- changes through the client role.
REVOKE TRUNCATE, REFERENCES, TRIGGER, MAINTAIN
  ON ALL TABLES IN SCHEMA public
  FROM authenticated;

-- Keep future tables aligned with the same least-privilege model for both
-- roles that currently own default privileges in the public schema.
ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA public
  REVOKE ALL ON TABLES FROM anon;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
  REVOKE ALL ON TABLES FROM anon;

ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA public
  REVOKE TRUNCATE, REFERENCES, TRIGGER, MAINTAIN ON TABLES FROM authenticated;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
  REVOKE TRUNCATE, REFERENCES, TRIGGER, MAINTAIN ON TABLES FROM authenticated;

COMMIT;
