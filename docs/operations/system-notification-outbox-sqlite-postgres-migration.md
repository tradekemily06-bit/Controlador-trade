# System-level notification outbox SQLite to PostgreSQL migration

## Scope and identity boundary

The legacy `notification-outbox.sqlite3` queue has no tenant or subject
columns. This runbook preserves it as a **system-global** delivery queue in
`controlador_system_notification_outbox`. It must never be assigned to a
tenant by guessing from payloads, device tokens, email addresses or other
fields.

The migration preserves each idempotency key, payload, retry count,
availability time, delivery timestamp and terminal status. In-flight leases
belong to the old worker process, so the snapshot requeues those rows as
PENDING and clears only their lease deadline/token. Attempt counts and payloads
remain unchanged.

## Preconditions

1. Stop the legacy notification worker and all producers that enqueue into the
   global SQLite queue.
2. Verify the exact source path and take an independent SQLite backup.
3. Provision the shared PostgreSQL schema with TLS and real provider/durability
   attestation. Confirm native PostgreSQL backup and isolated restore rehearsal.
4. Decide which system-level notification sink and credentials own these
   events. Do not silently route the global queue into a tenant-specific sink.
5. Keep `CONTROLADOR_SYSTEM_NOTIFICATION_OUTBOX_POSTGRES_ENABLED` disabled
   until the import and delivery tests pass.
6. Do not enable the system-level and tenant-level PostgreSQL outbox flags
   together. The runtime rejects this combination.

## Export and import

Construct `NotificationOutboxSQLitePostgresMigrator(sqlite_path, factory)`.
Call `export_snapshot(destination)`, review the SYSTEM_GLOBAL scope, row
count, requeued in-flight count, SHA-256 and byte size, then call
`import_snapshot(snapshot_path, manifest)`.

The importer validates the full snapshot hash and row digest, rejects
duplicate keys, conflicts and target-only rows, and imports the complete
queue in one transaction. Re-import is idempotent. Any conflict rolls back
the entire batch. The SQLite source remains untouched.

## Runtime selection and verification

The PostgreSQL implementation is
`PostgresPersistentNotificationOutbox`; it preserves the legacy
`enqueue/claim_due/mark_delivered/mark_failed/dispatch_due/status_counts`
contract and uses `FOR UPDATE SKIP LOCKED` plus fenced lease tokens.

Select it only with
`CONTROLADOR_SYSTEM_NOTIFICATION_OUTBOX_POSTGRES_ENABLED=1`. The flag is
off by default. Verify enqueue idempotency, concurrent claim exclusivity,
retry/backoff, stale lease recovery, dead-letter behavior and delivery
receipts after restart before cutover.

The global queue remains separate from the tenant-scoped notification inbox
and outbox. No recipient ownership is inferred, and no trading execution is
authorized by this migration.
