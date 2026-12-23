# Remote persistence — evidence and decision gate (2026-12-23)

## Purpose

Record the current read-only evidence before choosing the authoritative database for Controlador-trade. This is a decision gate, not authorization to change production infrastructure.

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

## Required decision

Choose exactly one authoritative Postgres database before implementing persistence adapters:
1. Keep the Lovable-managed Supabase database as canonical; or
2. Adopt the separately owned Supabase project as canonical and plan a controlled schema/data migration.

Do not dual-write or silently fall back between databases. Do not apply the tenant decision-record migration until the canonical database, verified JWT tenant claim issuance, grants, backup/recovery, and deployment configuration are reviewed.

## Next implementation gates

1. Inventory the existing schema and ownership model without reading credential values.
2. Verify the JWT issuer, audience, signature/JWKS, expiry, subject, and trusted tenant claim.
3. Define table-by-table tenant ownership and server-only access boundaries.
4. Wire one durable Postgres provider into the runtime and fail closed if it is unavailable; no SQLite/JSON fallback in remote production.
5. Add migration, RLS, cross-tenant isolation, idempotency, concurrency, backup/restore, and recovery tests.
6. Deploy only after explicit approval; then validate from independent devices and with the PC off.

## Safety and change boundary

This record and the companion SQL migration are on an isolated feature branch. Nothing here applies a database migration, changes secrets, creates cloud resources, merges code, or deploys the app. Broker order execution remains out of scope; analysis/history persistence must never authorize orders.

## References

- Supabase RLS: https://supabase.com/docs/guides/database/postgres/row-level-security
- Supabase JWTs: https://supabase.com/docs/guides/auth/jwts
- Supabase migrations: https://supabase.com/docs/guides/deployment/database-migrations
- Render services: https://render.com/docs/services
