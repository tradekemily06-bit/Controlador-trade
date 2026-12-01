# Legacy ecosystem preferences and notifications migration

## Scope and ownership

`EcosystemStateSQLitePostgresMigrator` migrates only the legacy
`preferences` and `notifications` keys from `ecosystem-state.sqlite3` into
`controlador_tenant_state`, under one explicitly supplied
`TenantContext`.

The legacy file has no tenant or subject columns. This procedure is permitted
only after confirming it came from the original single-user runtime and that
the selected identity is its actual owner. The tool never assigns the same
file to multiple tenants. Do not infer ownership from values inside the
preferences or notification payloads.

## Preconditions

1. Confirm the SQLite file belongs to one verified legacy single-user runtime.
2. Resolve the exact local subject configured by
   `CONTROLADOR_SINGLE_USER_IDENTITY`; the migration owner uses
   `tenant_id=local-single-user` and that exact subject.
3. Stop writes to the ecosystem state store and take an independent source
   backup.
4. Provision PostgreSQL with TLS and real shared/durable provider attestation.
5. Keep `CONTROLADOR_ECOSYSTEM_STATE_POSTGRES_ENABLED` disabled until import
   and runtime restart verification pass. This flag requires
   `CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED=1`.

## Export and import

Only after the owner has confirmed the file is from the original single-user runtime, construct `EcosystemStateSQLitePostgresMigrator(sqlite_path, factory, legacy_single_user_confirmed=True)`. The constructor deliberately refuses to proceed without this explicit confirmation.
Call `export_snapshot(trusted_local_context, destination)`, review the
explicit owner, key inventory, SHA-256 and size, then call
`import_snapshot(trusted_local_context, snapshot_path, manifest)`.

The exporter accepts only the preferences object and notifications list and
preserves the source. The importer validates the owner binding and snapshot
hash, compares the exact target owner keys, inserts both keys in one
transaction and rejects conflicting or target-only values. Re-import is
idempotent. A conflict rolls back all inserts.

## Runtime cutover

The runtime compatibility adapter is
`TenantBoundEcosystemStateStore`, backed by
`TenantScopedEcosystemState`. When the two PostgreSQL flags are explicitly
enabled, the runtime reads and writes preferences/notifications through the
same tenant+subject storage boundary as the rest of the ecosystem state.
Without the flag, the existing SQLite compatibility store remains active.

After import, restart the runtime and verify preferences and notification
history for the selected owner, then verify a different tenant with the same
subject string sees neither value. Retain the original SQLite file and
snapshot through the approved retention period.
