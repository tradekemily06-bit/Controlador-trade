# Signed tenant + subject PostgreSQL RLS

Status: implementation candidate; not yet enabled in the standalone production runtime.

## Implemented in migration 20

`security.postgres_tenant_rls_migrations.tenant_identity_roles_migration()` is migration 20. It creates the isolated identity-reader, membership-admin and audit-reader roles and grants only the control-plane permissions required for OIDC membership checks. The standalone runtime may apply this control-plane migration without enabling tenant data RLS.

`security.postgres_tenant_rls_migrations.tenant_subject_rls_migration()` is migration 21. It installs the database-side assertion verifier and forced row policies. It is deliberately excluded from the automatic identity-store startup path and is applied only through the explicit operator command `scripts/apply_postgres_security_migration.py`.

- 21 tables with direct `tenant_id + subject_id` ownership.
- 2 timeframe processing lease tables. Ownership columns are added; pre-existing rows with NULL ownership remain invisible to tenant/worker sessions.
- Assistant conversations and messages receive explicit tenant/subject ownership columns. A composite parent/child foreign key prevents a message from being attached to another subject's conversation. Legacy rows are not automatically assigned.
- All 6 fiscal reserve tables are protected by a private mapping from verified tenant+subject to a unique fiscal `owner_id`. No mapping is inferred from old owner strings.
- Fiscal owner mapping changes are written to an append-only audit table by a SECURITY DEFINER trigger.
- The economic calendar is shared reference data: tenant application role receives SELECT only; a separate ingester role receives INSERT only.
- Tenant directory and membership tables are control-plane data, accessed through separate identity-reader and membership-admin roles.
- Signing keys are held in a protected `security.rls_signing_keys` table. Application and worker roles have no key-table access.

The migration checks that the application role is not superuser, does not have BYPASSRLS, CREATEDB or CREATEROLE, inherits the scoped data role, and does not own protected tables or inherit verifier/admin/worker/identity/ingester/audit roles.

## Assertion contract

The signer emits a short-lived HMAC-SHA256 assertion containing:

- `tenant_id`
- `sub` (subject/user)
- `iss` (issuer)
- `aud = controlador-postgres-rls`
- `kid`, `iat`, and `exp`

PostgreSQL verifies the HMAC, active key, issuer, audience, non-empty tenant and subject, numeric time claims, expiry, future issue time, maximum age and maximum TTL. The verifier returns both tenant and subject claims. Missing, malformed, forged, expired or wrong-audience assertions resolve to NULL; RLS therefore denies access.

The SQL comparison helper uses a full scan/XOR but PostgreSQL/PLpgSQL does not promise formal constant-time execution. This is defense-in-depth, not a cryptographic certification.

## Database role boundaries

| Role | Intended authority |
|---|---|
| `controlador_app` / inherited `controlador_tenant_data` | Tenant + subject scoped application tables; no leases, signing keys, identity data, fiscal owner map, or admin roles |
| `controlador_tenant_worker` | Tenant + subject scoped timeframe watch/results, leases and notification outboxes only |
| `controlador_identity_reader` | Read tenant directory and memberships for authentication |
| `controlador_membership_admin` | Operator-controlled membership/directory writes and audit inserts |
| `controlador_fiscal_owner_admin` | Explicit fiscal owner binding SELECT/INSERT/UPDATE; no DELETE |
| `controlador_audit_reader` | Read membership and fiscal owner-binding audit records |
| `controlador_calendar_ingester` | Insert shared economic-calendar observations |
| `controlador_rls_verifier` | NOLOGIN SECURITY DEFINER owner; reads signing keys and fiscal owner bindings, writes fiscal binding audit |

All helper roles are created without superuser, BYPASSRLS, CREATEDB or CREATEROLE. They are NOLOGIN roles; deployment operators must attach the correct role to separately provisioned login credentials. The app role must not be a member of any worker, verifier, identity, admin, ingester or audit role.

## Connection boundaries

- Tenant data connections require the request/task-local signed assertion context and reject autocommit.
- The assertion is injected with transaction-local `set_config('app.tenant_assertion', ..., true)` before each statement; it is re-injected after transaction boundaries.
- Schema migration connections are separate and explicitly marked as migration-authorized. Migration authority is not a production durability attestation.
- Identity lookup, membership administration, fiscal owner administration, calendar ingestion and worker connections must each use their own role credentials.

## PostgreSQL 16 CI proof

The dedicated workflow starts a clean PostgreSQL 16 server and uses separate non-owner, non-superuser, non-BYPASSRLS application and worker logins. It checks all 31 tenant-owned protected tables have RLS enabled and forced, and tests cross-tenant/cross-subject reads and writes, Assistant ownership, fiscal owner mapping, lease role separation, forged/expired/missing-audience assertions, signing-key secrecy and identity-table denial.

This CI proves the migration and representative adversarial paths on an isolated test database. It does not certify production credentials, real OIDC/JWKS, key rotation/revocation, backup/restore, or every application query.

## Runtime integration still blocked

Do **not** enable remote PostgreSQL tenant data storage yet. Remote OIDC identity validation is wired separately and does not imply that the tenant data RLS migration has been applied.

The current `StandaloneRuntime` and background worker wiring have not been converted to use these separate role factories end-to-end. In particular, `TenantConnectionTimeframeMonitor.run_once()` currently scans all enabled watches without an owner context. Under forced RLS it must be changed to process one verified tenant+subject at a time, with a signed worker assertion propagated into each thread and heartbeat. The same owner-scoped treatment is required for notification delivery and OAuth refresh workers.

The remote OIDC path now uses separate `CONTROLADOR_POSTGRES_SCHEMA_DSN` and `CONTROLADOR_POSTGRES_IDENTITY_DSN` credentials, and the WSGI boundary issues the signed tenant+subject assertion. The operator membership script uses `CONTROLADOR_POSTGRES_MEMBERSHIP_ADMIN_DSN`. The tenant data/worker DSNs, signer secret-manager provisioning and a verified legacy Assistant ownership migration plan are still required before tenant data storage can be enabled.

Until those changes and end-to-end HTTP/worker-to-PostgreSQL tests are complete, keep remote PostgreSQL tenant access disabled. This migration must not be applied to the operational database as part of this PR.
