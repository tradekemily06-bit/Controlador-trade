# Tenant state and decision-memory SQLite to PostgreSQL migration

## Purpose and safety boundary

This runbook describes the explicit, per-owner migration primitive in
`core/tenant_state_sqlite_postgres_migration.py`. It covers tenant ecosystem
state and the decision-memory index stored as tenant-state keys. It is not a
startup migration, does not change runtime defaults, and does not authorize
trading execution.

SIMULAÇÃO remains the default. REAL, broker order submission, and movement of
funds remain disabled. Keep the SQLite source and all exports until a separate
retention decision is approved.

## Current readiness

The migrator and its PostgreSQL integration tests are implemented. CI run
[46533939465](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46533939465)
passed, including live PostgreSQL integration tests for owner-scoped export,
import, idempotent re-import, source preservation, conflict rollback, and
decision-memory behavior.

This is not authorization to migrate production data. The current
`EnvironmentPostgresConnectionFactory` deliberately reports
`production_durable=False`; the migrator refuses construction unless the
provider explicitly attests both `shared_database=True` and
`production_durable=True`. Do not bypass those checks or fake the attestation.
A separately reviewed provider attestation and a successful native PostgreSQL
backup/restore rehearsal are prerequisites.

## Preconditions

Before any non-test migration:

1. Obtain an approved maintenance window and identify exactly one tenant and
   authenticated subject. Resolve the `TenantContext` from the trusted identity
   layer; never accept tenant or subject ownership from an untrusted request.
2. Confirm the target is the approved shared PostgreSQL service, with TLS
   verification, least-privilege credentials, tenant-scoped schema constraints,
   monitoring, and tested connection limits.
3. Provision the target schema and confirm native PostgreSQL backup plus
   isolated restore have been rehearsed successfully.
4. Confirm both source SQLite and target PostgreSQL have fresh, independently
   verified backups. Record backup IDs and timestamps in the change ticket.
5. Stop or quiesce writes for the selected owner for the export/import window.
   The SQLite online backup gives a consistent snapshot, but it does not capture
   writes made after that snapshot. Do not cut over while writes are continuing.
6. Confirm the destination export directory is access-restricted, encrypted at
   rest, has sufficient free space, and is outside the live SQLite directory.
7. Review the manifest owner, row count, key list, and hashes before import.

If any precondition is unavailable, stop. Do not enable
`CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED` or
`CONTROLADOR_DECISION_MEMORY_POSTGRES_ENABLED`.

## Export

The operator must run the migrator from a controlled maintenance process using
the repository's pinned dependencies and trusted runtime configuration. Build
the source adapter from the exact SQLite file used by the running installation,
and build the PostgreSQL adapter only from the approved, attested connection
factory.

The public API is:

- `TenantStateSQLitePostgresMigrator(sqlite_storage, postgres_storage)`
- `export_snapshot(trusted_tenant_context, destination_path)`

The export operation refuses a symlink/non-file source, an existing destination,
a destination inside the live SQLite directory, and an existing manifest. It
uses SQLite's online backup API to create a consistent snapshot. The manifest
binds the snapshot SHA-256 and size to the tenant/subject owner, row count,
ordered keys, and canonical row hash. The source is not deleted or modified.

Store the returned snapshot and manifest as a matched pair. Preserve their
checksums and access log with the change record. Do not edit either file.

## Pre-import review

Verify all of the following before import:

- Manifest format is `controlador-tenant-state-migration-v1`.
- Tenant and subject exactly match the approved owner in the change ticket.
- Snapshot SHA-256 and byte size match the manifest.
- Row count, ordered keys, and canonical row hash match.
- The snapshot passes SQLite `integrity_check` and has the expected
  `tenant_state` schema.
- The target is the intended isolated PostgreSQL environment and not a
  production database unless a separately approved production migration exists.

The import method repeats integrity, owner, size, hash, schema, and row checks;
manual review does not replace those checks.

## Import and reconciliation

The public API is:

- `import_snapshot(trusted_tenant_context, snapshot_path, manifest_path)`

Import initializes the PostgreSQL tenant-state schema and processes only the
selected tenant+subject slice in a single transaction. Identical existing rows
are counted as unchanged. A conflicting value or timestamp, or any unexpected
extra target row in that owner slice, aborts the transaction. The complete
target owner slice is reconciled against the snapshot before commit.

A successful result must report:

- `status=IMPORTED`
- `reconciliation_passed=true`
- `transaction_committed=true`
- `source_snapshot_preserved=true`
- `execution_authorized=false`

An identical re-run must insert zero rows and report all snapshot rows as
unchanged. This is the idempotency check, not a reason to skip the review.

## Failure, retry, and rollback

Any exception during import rolls back the active PostgreSQL transaction. The
SQLite source, snapshot, and manifest remain intact. Correct the cause and
repeat only after confirming the target owner slice is in the expected state.
A conflict is not to be overwritten automatically.

If a committed target must be abandoned, do not delete or rewrite audit/state
rows ad hoc. Keep the SQLite source authoritative, disable the unapproved
PostgreSQL feature flag, preserve evidence, and use a separately reviewed
reconciliation/rollback procedure. This migrator intentionally provides no
post-commit destructive rollback.

## Cutover gate

Do not cut over the runtime until all of these are separately evidenced:

- provider attestation is real and reviewed, not a test double;
- OIDC identity and tenant membership are validated per request;
- tenant/subject isolation and permission-denial tests pass against the deployed
  configuration;
- native PostgreSQL backup is published to the configured immutable offsite
  store and verified;
- an isolated restore drill completes, with integrity and application-level
  checks recorded;
- migration rehearsal and reconciliation are approved by the data owner;
- runtime composition tests prove both tenant state and decision memory use the
  intended PostgreSQL adapter after restart.

Until then, SQLite remains the active default and both PostgreSQL feature flags
remain off.

## Validation evidence and remaining work

The automated PostgreSQL integration suite currently covers owner-scoped
export/import, idempotent re-import, preservation of the SQLite source,
conflicting-key rollback, and decision-memory persistence/recovery and
execution-authority denial. CI passing is automated evidence only; it is not a
production migration, OIDC deployment proof, AWS upload, or restore drill.

Related implementation and tests:

- `core/tenant_state_sqlite_postgres_migration.py`
- `security/test_postgres_tenant_state_migration_integration.py`
- `security/test_postgres_live_integration.py`
- `integration/standalone_runtime.py`
- `docs/POSTGRES_RUNTIME_STORAGE_INVENTORY.md`
