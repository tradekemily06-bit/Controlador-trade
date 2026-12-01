# PostgreSQL production storage adapter

## Scope

The optional `PostgresProductionStore` implements the provider-neutral `ProductionStore` contract. It stores JSON records under a composite `(tenant_id, record_id)` key and applies a transaction-local tenant context on every operation. PostgreSQL Row-Level Security (RLS) is enabled and forced by migration.

This is an implementation milestone, not a production-readiness declaration. The existing SQLite databases remain the active local runtime stores. No SQLite database is copied, migrated, renamed, or deleted by this adapter.

## Provisioning

1. Provision PostgreSQL with TLS and encrypted storage using the infrastructure provider.
2. Apply `storage/migrations/0001_tenant_scoped_ecosystem_records.sql` using a dedicated migration/owner role.
3. Create a separate runtime role with only SELECT, INSERT, and UPDATE on `public.ecosystem_records`.
4. The runtime role must not be a superuser, table owner, or have `BYPASSRLS`; it must not have TRUNCATE or schema migration privileges.
5. Configure `CONTROLADOR_POSTGRES_DSN` through the deployment secret manager. Never commit the DSN or credentials.
6. Install the optional dependency with `python -m pip install -r requirements-storage.txt`.

## Tenant isolation

Every adapter operation requires a non-empty tenant ID. Each transaction sets `app.tenant_id` locally and includes tenant scope in its SQL. The migration uses `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY`.

RLS is defense in depth, not identity authentication. The tenant ID must come from a trusted, authenticated identity boundary. A runtime role that can arbitrarily choose `app.tenant_id` can still request another tenant's context; do not treat this setting as proof of identity. Production deployment must prevent untrusted clients from supplying tenant IDs and must keep the database credentials server-side.

## Validation boundary

Unit tests use a fake DB-API connection and verify tenant context, scoped SQL, composite-key upsert, payload validation, and bounded list operations. They do not prove PostgreSQL server behavior, TLS, role grants, RLS enforcement, backups, failover, or restore.

Before marking storage READY, run integration tests against a real PostgreSQL instance using the actual least-privilege runtime role, including cross-tenant read/write denial, owner/BYPASSRLS checks, transaction rollback, concurrent upserts, connection interruption, backup/restore, and migration rollback. Until that evidence exists, `production_storage` must remain NOT_CONFIGURED / NOT_DURABLE and production operations must remain fail-closed.
