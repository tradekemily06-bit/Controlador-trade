# SQLite to PostgreSQL migration rehearsal

## Current implementation

`build_sqlite_bundle` creates a portable, tenant-labelled export from one or more SQLite databases. It opens each source read-only, makes an in-memory SQLite backup snapshot, runs `PRAGMA quick_check`, exports schema objects and table rows, preserves BLOB values as base64, records per-table row counts and SHA-256 digests, and verifies the resulting ZIP before returning it.

The source SQLite files are never modified, renamed, or deleted. The bundle is a migration rehearsal artifact, not a PostgreSQL import and not a cutover.

## Mandatory quiescence

The caller must stop all writers across all source databases and provide a successful quiescence check. SQLite's backup API produces a consistent snapshot per database file, but three separate databases do not share one cross-database transaction. Exporting while the application is writing could therefore produce mismatched application state even if each individual SQLite snapshot is valid.

The current Windows maintenance workflow already has a stop/lock/backup discipline; production migration must reuse that discipline and verify the runtime is stopped before invoking the bundle builder.

## Reconciliation and cutover still required

Before a PostgreSQL cutover:
1. Inventory the actual SQLite schemas, indexes, triggers, views, sequences, and data ownership.
2. Map every application table to a reviewed PostgreSQL schema; JSON archive rows are not a substitute for native relational tables.
3. Import into isolated staging tables using a dedicated migration role.
4. Compare source and destination table counts, primary-key sets, canonical row hashes, nulls, numeric precision, timestamps, and BLOB hashes.
5. Run application-level invariants and cross-table reconciliation.
6. Run read-only shadow queries against both stores and compare results.
7. Keep SQLite unchanged and retain a tested rollback path.
8. Cut over only after an explicit maintenance window and a verified restore point.

## Validation boundary

Unit tests use temporary SQLite files and verify read-only source preservation, BLOB encoding, tenant labels, schema/table digests, row counts, and tamper detection. They do not validate the user's live databases, PostgreSQL import, schema compatibility, multi-database application consistency, production backup, or rollback.

No active SQLite data has been migrated. PostgreSQL remains NOT_CONFIGURED / NOT_DURABLE until a real PostgreSQL integration and full reconciliation are completed.
