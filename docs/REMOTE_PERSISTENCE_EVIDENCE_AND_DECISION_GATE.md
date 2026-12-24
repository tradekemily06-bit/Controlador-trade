# Remote persistence — evidence and decision gate (2026-12-23)

## Purpose

Record the current read-only evidence and the selected authoritative database for Controlador-trade. This decision does not authorize production schema or infrastructure changes.

## Verified evidence

- The Lovable project has its managed Supabase database enabled.
- The Lovable-managed database contains 19 public base tables.
- Row-level security is enabled on all 19 tables inspected.
- `FORCE ROW LEVEL SECURITY` is not enabled on those tables.
- Two credential-bearing tables inspected (`broker_ingestion_credentials` and `connection_webhook_secrets`) have no user-facing RLS policies and no grants to `authenticated` or `anon`; observed grants were limited to administrative/server roles. Treat these as server-only until their access paths are reviewed. Do not expose them through client queries.
- A separate Supabase project previously inspected for this work had no public tables and no recorded migrations.
- The connected Render workspace previously returned no services and no Postgres instances.
- The application repository still contains local SQLite/JSON persistence paths. The production tenant repository/preflight contract is not yet wired as the app's authoritative runtime store.
- Remote OIDC/JWT issuer, audience, JWKS and tenant-claim verification are not proven configured end-to-end.

## Selected database

**Decision recorded on 2026-12-23 from the user's explicit confirmation: keep the Supabase database already managed/connected by the Lovable project as the canonical database for the current implementation phase.**

The separately owned Supabase project (`controlador-comércio`) remains unused and must not receive mirrored writes or migrations. Reconsider migration only if later evidence shows a concrete continuity, ownership, or cost advantage that justifies the migration risk.

This selection identifies the target database; it is **not** approval to apply SQL, alter production tables or policies, change secrets, connect a second database, or deploy.

## Required implementation gates

1. Inventory the existing schema and ownership model without reading credential values.
2. Verify the JWT issuer, audience, signature/JWKS, expiry, subject, and trusted tenant claim.
3. Define table-by-table tenant ownership and server-only access boundaries.
4. Wire one durable Postgres provider into the runtime and fail closed if it is unavailable; no SQLite/JSON fallback in remote production.
5. Add migration, RLS, cross-tenant isolation, idempotency, concurrency, backup/restore, and recovery tests.
6. Deploy only after explicit approval; then validate from independent devices and with the PC off.

## Safety and change boundary

This record is on an isolated feature branch. The companion SQL migration remains prepared but unapplied. Nothing here changes the production database, secrets, cloud resources, merges code, or deploys the app. Broker order execution remains out of scope; analysis/history persistence must never authorize orders.

## References

- Supabase RLS: https://supabase.com/docs/guides/database/postgres/row-level-security
- Supabase JWTs: https://supabase.com/docs/guides/auth/jwts
- Supabase migrations: https://supabase.com/docs/guides/deployment/database-migrations
- Render services: https://render.com/docs/services

## User-JWT key boundary

The request-scoped PostgREST adapter must accept only a public/anon API key alongside
the verified user's bearer token. It rejects Supabase secret-key formats and legacy
JWT keys whose payload role is not `anon`. This is defense in depth: the user JWT
remains the authorization identity and RLS boundary; a service-role credential must
never be placed in the browser-facing or request-scoped user store configuration.

Automated tests cover legacy anon acceptance, service-role rejection, secret-key
rejection, and cross-tenant rejection before any network request.
