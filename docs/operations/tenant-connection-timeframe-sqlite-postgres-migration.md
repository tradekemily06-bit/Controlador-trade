# Tenant connection timeframe monitor SQLite to PostgreSQL migration

## Scope

`TenantConnectionTimeframeSQLitePostgresMigrator` migrates the selected
tenant+subject slice from `tenant-connection-timeframe-monitor.sqlite3`:

- provider-connection watch definitions and last processed candle/status;
- per-candle analysis results;
- per-connection notification outbox events, attempts and terminal delivery
  state.

The processing-lease table is intentionally not migrated. It represents
ephemeral worker ownership, not durable business history.

## Preconditions

1. Resolve the trusted tenant and subject through the OIDC identity boundary.
2. Stop the per-connection timeframe worker and pause provider callbacks for
   the selected owner. No worker may claim or update outbox events during the
   snapshot/import window.
3. Verify the active SQLite path and take an independent source backup.
4. Confirm the PostgreSQL target is provisioned with the canonical schema and
   real shared-database/durability attestation.
5. Confirm native backup and isolated restore rehearsal have passed.
6. Keep `CONTROLADOR_TENANT_CONNECTION_TIMEFRAME_POSTGRES_ENABLED` disabled
   until migration and runtime cutover are approved.

## Export

Call `export_snapshot(trusted_context, destination)`. The exporter verifies
SQLite integrity and required tables, exports only the selected owner slice,
and binds the snapshot to a SHA-256 manifest.

Unfinished outbox events have old `lease_until` and `lease_token` cleared in
the snapshot so they can be safely reclaimed after cutover. Their attempt
counts and error history are preserved. The source rows are not modified.
Processing leases are omitted because their owner tokens belong to the old
worker process.

## Import and reconciliation

Call `import_snapshot(trusted_context, snapshot_path, manifest)`. Watches,
results and notification outbox events are imported in one PostgreSQL
transaction. Identical rows are unchanged; conflicting values, duplicate
keys, owner mismatches, and target-only owner rows abort and roll back the
entire import.

An identical re-import inserts zero rows. Confirm that watch definitions and
last processed candles are present, results retain their candle timestamps,
and unfinished outbox events have no stale lease token while preserving
attempt counts.

## Cutover

Start the PostgreSQL-backed monitor only after successful reconciliation,
post-restart adapter verification and provider/session validation. The monitor
performs analysis and notification dispatch only; it does not submit broker
orders or authorize REAL execution.

Keep the SQLite source and snapshot through the agreed retention period.
