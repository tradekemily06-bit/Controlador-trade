# Generic market timeframe monitor SQLite to PostgreSQL migration

## Scope

`MarketTimeframeSQLitePostgresMigrator` migrates one trusted tenant+subject
slice from `market-timeframe-monitor.sqlite3`:

- `market_timeframe_watch_v2`: enabled subscriptions and last processed
  candle/signal/status;
- `market_timeframe_results_v2`: immutable per-candle analysis results.

The process-local processing-lease table is deliberately excluded. It contains
ephemeral worker ownership and must not be replayed after cutover. The source
SQLite file is preserved.

The monitor's pre-tenant tables (`market_timeframe_watch` and
`market_timeframe_results`) are only eligible for the explicitly configured
local single-user owner. Initialize the legacy monitor with that trusted local
context first so its existing compatibility import runs. Before export, the
migrator verifies that every legacy watch/result row has an exact matching v2
row for that owner; missing or conflicting mappings stop the export. Never map
those rows to a remote tenant or infer a tenant from payload fields.

## Preconditions

1. Resolve the trusted tenant+subject context from the authenticated identity
   boundary. For legacy single-user rows, use only the configured local owner.
2. Stop the market timeframe monitor and pause subscriptions/writes for the
   selected owner during snapshot and import.
3. Verify the exact SQLite path and take an independent source backup.
4. Provision the canonical PostgreSQL schema using the approved shared
   provider, TLS verification and real durability attestation.
5. Confirm native PostgreSQL backup and isolated restore rehearsal have passed.
6. Keep `CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED` disabled until the
   import and post-restart runtime verification are approved.

## Export and import

Construct `MarketTimeframeSQLitePostgresMigrator(sqlite_path, factory)`.
Call `export_snapshot(trusted_context, destination)`, review the owner,
row counts, SHA-256 and byte size, then call
`import_snapshot(trusted_context, snapshot_path, manifest)`.

The importer validates the owner and checksum, imports both tables in one
PostgreSQL transaction, and rejects duplicate keys, conflicting rows and
target-only rows. Re-import of identical data inserts zero rows. Any conflict
rolls back both tables. Processing leases are not copied; they are reacquired
by the new worker after restart.

## Cutover and rollback boundary

After reconciliation, restart the monitor against the PostgreSQL adapter and
verify subscriptions/results for the exact owner. Keep the source and snapshot
until the data owner approves retention. Do not delete or mutate the SQLite
source as part of this migration. If validation fails, leave SQLite
authoritative and keep the PostgreSQL flag disabled; do not perform ad hoc
post-commit deletion.

The monitor performs read-only analysis and never authorizes order execution.
