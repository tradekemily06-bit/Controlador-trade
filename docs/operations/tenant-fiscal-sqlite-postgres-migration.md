# Controlled tenant fiscal SQLite -> PostgreSQL migration

This is an operator-run migration procedure. It is not called by application
startup and does not enable PostgreSQL runtime feature flags.

## Preconditions

- Resolve the owner from the trusted authentication boundary and pass the
  resulting `TenantContext`. Never construct a context from request body data.
- Use the matching per-owner SQLite shard from `TenantFiscalStoreFactory`.
- Provision a separate PostgreSQL sandbox schema first. The supplied connection
  factory must attest `shared_database=True` and `production_durable=True`;
  this is an explicit provider assertion, not a property inferred by the code.
- Run the PostgreSQL-native backup and isolated restore rehearsal before any
  production migration. CI integration tests do not replace that rehearsal.

## Export and import

The caller creates the shared PostgreSQL storage adapter using the provisioned
connection factory, then explicitly invokes:

```python
from pathlib import Path

from core.tenant_fiscal_sqlite_postgres_migration import (
    TenantFiscalSQLitePostgresMigrator,
)

migrator = TenantFiscalSQLitePostgresMigrator(
    sqlite_tenant_fiscal_store_factory,
    postgres_fiscal_storage,
)

exported = migrator.export_snapshot(
    trusted_tenant_context,
    Path(backup_directory) / "tenant-fiscal.sqlite3",
)

result = migrator.import_snapshot(
    trusted_tenant_context,
    exported["snapshot"],
    exported["manifest"],
)
```

The export is a SQLite online-backup snapshot; the live SQLite file is opened
read-only and is not removed. The sidecar manifest records the opaque owner
key, snapshot SHA-256 and size, table row counts, column lists, primary keys,
and per-table hashes.

Import validates the manifest, file hash, SQLite integrity, foreign keys,
required tables, and owner scope. It then imports the six fiscal tables in
parent-before-child order inside one PostgreSQL transaction. Existing primary
keys are accepted only when the stored row is identical; a divergent row or a
target-only row for the same owner aborts the transaction. The complete owner
slice is reconciled before commit.

## Failure and rollback boundaries

- Any import error rolls back every insert made by that import transaction.
- The original SQLite database and exported snapshot remain available.
- A successful commit is not automatically reversible. Fiscal review history
  is append-only, so do not delete committed audit rows as a rollback shortcut.
  If a post-commit correction is required, use a separately reviewed
  compensating procedure.
- Never overwrite a conflicting PostgreSQL row or reassign records between
  tenant/subject owners.

## Not yet authorized

- No production migration has been run by this tool.
- No PostgreSQL runtime feature flag is enabled by this procedure.
- This does not prove AWS S3/KMS backup delivery or PostgreSQL restore
  readiness; those require their own provisioned sandbox drills and evidence.
- SIMULAÇÃO remains the default; REAL execution and order submission remain
  disabled.
