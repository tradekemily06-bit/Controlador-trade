# Economic calendar SQLite to PostgreSQL migration

## Scope

`integration/economic_calendar_sqlite_postgres_migration.py` migrates the
global append-only `economic_calendar_observations` history from
`economic-calendar.sqlite3` into
`controlador_economic_calendar_observations`.

Calendar observations are global source-backed market context, not tenant
records. Do not attach them to a tenant or subject. The migrator preserves the
publisher-scoped event key and each observation timestamp, including revisions
as separate append-only observations.

## Preconditions

1. Quiesce calendar ingestion and the calendar worker during export/import.
2. Verify the SQLite file is the active calendar history and take a verified
   source backup.
3. Provision the PostgreSQL schema using the canonical migration chain and
   confirm the provider's real shared-database/durability attestation.
4. Verify PostgreSQL backup and isolated restore rehearsal.
5. Keep `CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED` disabled until the
   migration and runtime cutover are approved.

## Export

Instantiate `EconomicCalendarSQLitePostgresMigrator` with the active
`economic-calendar.sqlite3` path and the attested PostgreSQL connection
factory. Call `export_snapshot(destination)`.

The exporter runs SQLite `integrity_check`, verifies the expected table,
exports all observations in stable publisher/event/time order, and returns a
manifest with SHA-256, byte size, row count, and source-preservation status.
The source database is opened read-only and is never modified.

## Import and reconciliation

Call `import_snapshot(snapshot_path, manifest)`. The importer validates
checksum, size, format, row shapes and duplicate source keys, then inserts
observations in one PostgreSQL transaction. Existing identical observations
are unchanged. A differing row with the same
`(source_id, source_event_id, observed_at)` key or any target-only row aborts
and rolls back the transaction.

An identical re-import must insert zero rows and report all observations
unchanged. Verify publisher IDs, event IDs, observation timestamps, schedule
precision, status, impact and payloads through
`SQLiteEconomicCalendarStore(storage=PostgresTenantConnectionTimeframeStorage)`.

## Failure and cutover

On failure, preserve the SQLite source, snapshot, manifest and target evidence.
Never update or delete historical observations to force reconciliation. The
PostgreSQL table is append-only by trigger; corrections are new observations,
not mutations.

After successful rehearsal, enable
`CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED` only with the approved
provider attestation and post-restart runtime verification. This migration
does not fetch new market data or imply that the calendar feed itself is
configured and healthy.
