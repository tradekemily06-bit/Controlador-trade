# PostgreSQL tenant + subject RLS implementation

Status: implementation in progress; not production-certified.

## Implemented in this branch

- Migration version 20 creates a protected signing-key table and a SECURITY DEFINER verifier.
- The verifier validates HMAC-SHA256, key status, issuer, audience, tenant, subject, issued-at and expiry. It returns both verified `tenant_id` and `subject_id`; invalid assertions return no claims.
- The migration enables and forces RLS on all 21 tables that already carry both tenant and subject columns. Each policy requires the exact signed pair.
- Identity directory and membership tables have separate NOLOGIN roles:
  - `controlador_identity_reader`: column-limited SELECT needed by membership verification.
  - `controlador_membership_admin`: SELECT/INSERT/UPDATE on directory and memberships, INSERT on membership audit.
  - `controlador_audit_reader`: SELECT on membership audit.
- The membership store accepts separate admin, identity-reader and schema/migration connection factories. OIDC middleware rejects the PostgreSQL membership store if it has not been given a distinct identity-reader factory.
- The shared economic calendar is readable through a SELECT-only RLS policy; ordinary application writes have no matching policy.
- Assistant, fiscal, and shared lease tables are FORCE-RLS with no policy yet. The application cannot read or write them through a normal non-BYPASSRLS role until their ownership model is implemented.
- The signer, request-local ContextVar scope, and scoped connection wrapper are implemented. The wrapper injects the assertion transaction-locally before each SQL statement and rejects autocommit connections.
- A PostgreSQL 16 adversarial workflow creates actual restricted login roles and tests cross-tenant, cross-subject, forged/expired assertion, identity/admin/audit role, and deny-by-default behavior.

## Required deployment configuration

When remote PostgreSQL RLS is required, set:

- `CONTROLADOR_POSTGRES_RLS_REQUIRED=1`
- `CONTROLADOR_POSTGRES_RLS_KEY_ID`
- `CONTROLADOR_POSTGRES_RLS_SIGNING_KEY_B64` — base64 of a random secret of at least 32 bytes, delivered through a secret manager, never committed.
- `CONTROLADOR_OIDC_ISSUER`, `CONTROLADOR_OIDC_AUDIENCE`, and `CONTROLADOR_OIDC_JWKS_URL` — issuer must match the issuer provisioned with the verification key.

A privileged deployment operator must provision the matching verification key in `security.rls_signing_keys`. The application role must not read that table. Rotation requires adding a new key, switching the signer, and deactivating the old key after all short-lived assertions expire.

The migration creates NOLOGIN group roles only. A DBA must create dedicated login roles and grant them membership in the appropriate group:
- identity service login → `controlador_identity_reader`
- operator provisioning service login → `controlador_membership_admin`
- audit reader login → `controlador_audit_reader`

The tenant-data login must be a non-owner, non-superuser, non-BYPASSRLS role and must not inherit any identity, membership-admin, audit, migration, or verifier role. It needs explicit table grants only for the 21 tenant+subject tables it actually uses. Do not grant broad schema ownership or `BYPASSRLS`.

## Integration still required before enabling production

1. The custom standalone runtime bootstrap must wrap every tenant-data PostgreSQL factory in `PostgresTenantAssertionConnectionFactory`. The wrapper must not be used for schema migrations or identity membership lookup. This branch does not silently switch the current local SQLite runtime to PostgreSQL.
2. The background worker runner must bind a fresh signed tenant+subject assertion for each authenticated tenant job and use the restricted worker/data role. No worker may scan tenant tables with an unscoped connection.
3. The two shared processing lease tables are currently deny-by-default. Design tenant+subject ownership or narrow SECURITY DEFINER lease functions with fencing before enabling PostgreSQL-backed timeframe workers.
4. Assistant conversations/messages need explicit tenant+subject ownership and parent-child consistency. They are currently blocked for remote database roles.
5. Fiscal `owner_id` records need an authoritative owner-to-tenant/subject mapping and consistent foreign keys. Never assume `owner_id = subject_id`. Fiscal tables are currently blocked for remote database roles.
6. The membership resolver must use the separate identity login. Membership mutations must use the separate admin login. The schema factory must be a privileged migration-only connection.
7. Deployment grants, key provisioning/rotation/revocation, connection-pool behavior, worker cancellation, and end-to-end HTTP-to-PostgreSQL wiring require separate validation.

## Proof and limitations

The PostgreSQL 16 workflow uses restricted login roles, not the schema owner, for the access-control assertions. It checks the role attributes and verifies that changing legacy `app.tenant_id` / `app.subject_id` settings does not override the signed claim.

The SQL byte comparison scans all bytes but PostgreSQL/PLpgSQL does not guarantee constant-time execution. Treat it as defense-in-depth, not a formal constant-time cryptographic primitive. The HMAC verification secret is stored in a protected database table for the verifier role; a database superuser/owner compromise is outside the protection RLS can provide.

A green CI run proves only the schema and test scenario in that workflow. It does not prove production grants, the real OIDC provider, key lifecycle, worker identity, every runtime repository, assistant/fiscal ownership, leases, backup/restore, or operational readiness.

No production database, deployed runtime, SQLite data, cloud resource, broker, or REAL execution is modified by this branch.
