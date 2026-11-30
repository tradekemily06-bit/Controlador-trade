# Assistant conversations and notification outbox migration

## Scope

This runbook covers two explicit SQLite-to-PostgreSQL migration tools:

- `assistant/legacy_conversation_postgres_migration.py`: legacy assistant
  conversations and message history.
- `core/tenant_notification_outbox_sqlite_postgres_migration.py`: one
  tenant+subject notification inbox and delivery-outbox slice.

Both tools create a hashed snapshot, validate its owner binding, import in a
single PostgreSQL transaction, reject conflicting target data, reconcile
existing rows, and preserve the SQLite source. Neither tool runs at startup.

## Critical legacy conversation identity constraint

The legacy `assistant-conversations.sqlite3` schema may contain both the old
subject-only SHA-256 owner digest and newer tenant+subject JSON-derived owner
digests. The migrator exports the legacy subject digest plus only the exact
tenant+subject digest for the supplied trusted `TenantContext`. The old
subject-only rows are safe to bind only when the operator has verified that
the source SQLite database is a single-user legacy store and that the subject
identity maps to exactly one tenant.

Do not reuse the same legacy SQLite conversation database to seed multiple
tenants. If the source's historical tenant ownership cannot be established,
stop and quarantine the source rather than guessing ownership. The migration
does not delete source rows.

## Preconditions

1. Use a maintenance window and stop conversation writes and notification
   publishing/dispatch for the selected owner.
2. Resolve tenant and subject only from trusted OIDC middleware and active
   membership; never accept owner IDs from request payloads.
3. Verify the PostgreSQL provider's real shared-database and durability
   attestation. Test doubles are only for CI.
4. Confirm PostgreSQL schema migrations are applied and native backup plus
   isolated restore have already been rehearsed.
5. Take and verify source SQLite and target PostgreSQL backups. Record backup
   IDs, timestamps, and hashes.
6. Restrict snapshot directory access and encrypt it at rest. Keep snapshots and
   manifests as immutable change evidence.
7. Keep all PostgreSQL runtime flags disabled during rehearsal.

## Assistant conversation history

Instantiate `LegacyAssistantConversationMigrator` with the exact
`assistant-conversations.sqlite3` path and the attested PostgreSQL connection
factory.

1. Call `export_snapshot(trusted_context, destination)`.
2. Review the manifest's tenant, subject, conversation count, message count,
   byte size, and SHA-256.
3. Confirm the SQLite source owner digest corresponds to the one authorized
   subject and that no multi-tenant ownership ambiguity exists.
4. Call `import_snapshot(trusted_context, snapshot_path, manifest)`.
5. Re-run the identical import. The second run must insert zero conversations
   and zero messages and report all rows unchanged.
6. Read back the migrated conversations through
   `PostgresAssistantConversationStore` or
   `TenantBoundPostgresAssistantConversationStore` using the same trusted
   `TenantContext`. Verify message order, content, timestamps, and idempotency
   keys. Runtime calls must pass the `TenantContext` object, not a
   caller-supplied tenant/subject string.

Existing conversation or message conflicts abort the entire transaction. The
migrator never overwrites a target history. The SQLite file remains intact.

## Notification inbox and outbox

Instantiate `TenantNotificationOutboxSQLitePostgresMigrator` with the exact
tenant-state SQLite path and the attested PostgreSQL connection factory.

1. Quiesce the selected tenant+subject notification publisher and workers so
   the inbox and delivery state cannot advance during the snapshot/cutover.
2. Call `export_snapshot(trusted_context, destination)`.
3. Review the tenant/subject, inbox presence, outbox row count, byte size, and
   SHA-256.
4. Call `import_snapshot(trusted_context, snapshot_path, manifest)`.
5. Re-run the identical import. It must insert zero outbox rows and reconcile
   all existing rows unchanged.
6. Verify inbox content and all outbox states, attempts, availability times,
   lease fields, delivery timestamps, and last errors. Do not reset leases or
   retry/dead-letter status as part of migration.

The importer compares existing rows exactly and rejects conflicting rows or
unexpected target-only rows. The inbox and outbox changes share one PostgreSQL
transaction. SQLite source data remains intact.

## Failure and rollback

Any exception rolls back the active PostgreSQL transaction. Do not manually
delete conflicting records or retry blindly. Preserve the snapshot, manifest,
logs, and target state; investigate the discrepancy and rerun only after an
approved reconciliation. There is no destructive post-commit rollback in
these migrators. Keep SQLite authoritative until a separately approved cutover
has passed all gates.

## Cutover gates

Do not enable conversation or notification PostgreSQL runtime flags until:

- OIDC signature, issuer, audience, expiry, subject, tenant membership, and
  per-request identity binding are verified in the deployed environment;
- cross-tenant and cross-subject access-denial tests pass;
- provider attestation is real and reviewed;
- backup publication to AWS S3 with AES-256-GCM/AWS KMS and immutable Object
  Lock is verified against the provisioned account;
- an isolated PostgreSQL restore drill succeeds and application-level history
  and outbox checks pass;
- migration rehearsals and owner reconciliations are approved;
- runtime composition tests prove both stores use the intended PostgreSQL
  adapters after process restart.

The migration tools are implementation, not evidence of a production
migration or an operational cutover. SIMULAÇÃO remains the default; REAL and
broker order submission remain disabled.


## Separate legacy global notification queue

The runtime also has `notification-outbox.sqlite3`, used by
`PersistentNotificationOutbox`. Unlike the tenant inbox/outbox above, this
legacy table has no tenant_id or subject_id columns. It is therefore not part
of the tenant-scoped migrator and must not be copied into an arbitrary tenant.
Its payloads require a separate inventory and explicit recipient/owner mapping.
Until that mapping and a destination contract are reviewed, keep this file
preserved and treat its migration as pending; do not claim that all historical
notifications have been migrated.
