# Browser-to-Supabase access review

Date: 2026-12-24

## Scope

Read-only review of `web/index.html`, `app.py`,
`security/supabase_auth_proxy.py`, `security/oidc_auth.py`, and
`storage/supabase_user_jwt_decision_store.py` on
`feat/supabase-tenant-decision-storage-contract`.

## Observed request path

- The browser submits login and refresh requests to the application's
  `/api/auth/*` endpoints.
- The browser sends the user access token to the application's
  `/api/tenant/*` endpoints.
- The backend auth proxy uses `SUPABASE_URL` and
  `SUPABASE_ANON_KEY` to call Supabase Auth over HTTPS.
- The decision store uses the public/anon key plus the verified user's
  bearer access token for PostgREST. It does not use a service-role key.
- The reviewed browser code contains no direct Supabase client initialization
  or direct PostgREST table request; it calls the application API endpoints.

## Permission-migration implication

The reviewed UI path does not appear to require direct `anon` table grants.
This supports the proposed removal of `anon` table privileges, but it is not
a complete compatibility proof: other frontend bundles, service workers,
older clients, external integrations, and generated application code were
not exhaustively audited.

The migration remains prepared-only and must not be applied until:
1. the complete deployed asset set and integrations are checked;
2. sequence and function grants/default privileges are audited;
3. the exact SQL is tested against a disposable PostgreSQL instance or
   otherwise validated against the hosted server version;
4. a recoverable backup and rollback plan are verified; and
5. the user explicitly approves the production change.

## Current safety boundary

No live database permissions, schema, data, secrets, hosting resources, or
published app were changed by this review. No broker execution is enabled.
