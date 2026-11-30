# Fiscal domain PostgreSQL migration contract

Date: 30 November 2026
Branch: `fix/six-visible-areas-memory-capability`

## Scope

This contract covers the complete fiscal persistence boundary discovered in the
current branch:

- The shared legacy database `fiscal-reserve.sqlite3`, constructed by
  `StandaloneRuntime`, containing the reserve ledger, foreign pending queue,
  foreign review history, Brazilian pending queue and Brazilian review history.
- Per-tenant/per-subject SQLite shards created by `TenantFiscalStoreFactory`,
  each containing the same three repository families.
- Existing export/backup and isolated restore-validation behavior.

This is a migration specification, not a PostgreSQL implementation or cutover.
No production data has been copied and SQLite remains active.

## Verified repository contracts

### 1. Reserve ledger

Source: `finance/fiscal_reserve.py`; schema upgrade:
`finance/fiscal_schema.py`.

Tables:

- `fiscal_reserve_settings`: owner-scoped category and rate, with
  `rate_source` in DEFAULT / USER_CONFIGURED / LEGACY_UNKNOWN.
- `fiscal_reserve_entries`: immutable-by-convention realized-result ledger,
  owner-scoped unique (category, reference), with stored rate and calculated
  amount captured at posting time.

Required guarantees:

- A posting checks the owner's configured rate and inserts the entry in one
  transaction. Preserve duplicate rejection for (owner, category, reference).
- Settings updates are owner-scoped and must not overwrite another owner's rate.
- Negative results remain recorded; no loss-offset calculation is inferred.
- Foreign assets/results remain pending until explicit classification and
  documented FX conversion; no generic foreign tax rate may be applied.
- Planning estimates must remain clearly distinct from tax assessment or money
  movement.

### 2. Foreign queue and review history

Source: `finance/fiscal_pending_queue.py`; schema upgrade:
`finance/fiscal_schema.py`.

Tables:

- `fiscal_reserve_pending_foreign`: owner-scoped pending item, source currency,
  amount/result kind, instrument, jurisdiction, event date, optional FX evidence,
  classification fields and supporting evidence.
- `fiscal_pending_reviews`: append-only review records linked to the pending
  item by the composite owner/item identity.

Required guarantees:

- A review must verify that the pending item belongs to the same owner before
  insertion; the database must enforce the composite foreign key.
- Review history must reject UPDATE and DELETE at the database boundary.
- Pending records remain excluded from reserve totals and do not calculate tax.
- Preserve all classification/evidence fields, including fields added by later
  SQLite migrations, rather than importing only the original columns.

### 3. Brazilian queue and review history

Source: `finance/fiscal_domestic_pending.py`; schema upgrade:
`finance/fiscal_schema.py`.

Tables:

- `fiscal_reserve_pending_domestic`: owner-scoped domestic pending item,
  reference, category candidate, instrument, market scope, event/result details
  and classification status.
- `fiscal_domestic_pending_reviews`: append-only review history linked by
  (owner_id, pending_id).

Required guarantees:

- Unique (owner_id, reference) and (owner_id, pending_id).
- Composite foreign key from review history to the matching owner's pending
  item, with RESTRICT behavior.
- Review history rejects UPDATE and DELETE at the database boundary.
- Domestic pending items remain pending and excluded from reserve totals until
  the existing classification process authorizes a transition.

## Critical ownership and migration distinction

There are two different existing data populations:

1. The shared legacy file is migrated by `migrate_fiscal_schema()` using one
   configured owner. That migration explicitly rejects tables containing more
   than that one owner.
2. Tenant shards are created from a verified `TenantContext`, with opaque
   owner IDs derived from tenant AND subject. The factory is a local SQLite
   isolation primitive and is not connected to remote request handling.

Therefore, the legacy single-owner SQLite migration function must NOT be reused
as a bulk multi-tenant PostgreSQL migration. It would reject multi-owner data or
risk an incorrect ownership mapping if its safeguards were bypassed.

A separate import process must build an explicit source-to-target ownership
manifest. The manifest must map each legacy configured owner and each tenant
shard to one verified target tenant/subject principal. It must never derive
ownership from row payloads, filenames alone, or request-supplied IDs. Ambiguous
or orphaned records must stop the import for review; they must not be assigned
to a default tenant.

## PostgreSQL target requirements

The PostgreSQL adapter must use normalized relational tables, not a JSONB
read-modify-write blob. At minimum it must preserve:

- owner-scoped primary/unique constraints for settings, entries and pending
  references;
- composite foreign keys for both review tables;
- database-enforced append-only triggers for both review-history tables;
- atomic posting of reserve entries and atomic insertion of reviews;
- owner predicates on every read and write, with ownership derived only from
  verified server-side identity;
- deterministic ordering and pagination used by the existing repositories;
- explicit transaction rollback on any failed multi-row operation;
- decimal-safe monetary/rate representations and lossless import of existing
  numeric values and timestamps;
- migration/version metadata and auditable import batch identifiers.

The adapter must expose repository-level operations matching the three existing
repository classes. It must not claim compatibility merely by implementing the
generic `TenantAtomicListStorage` protocol.

## Import and reconciliation protocol

1. Freeze a consistent source snapshot (or use SQLite online backup) for the
   shared legacy file and every managed tenant shard. Record source file identity,
   byte size, SHA-256, schema version and backup timestamp.
2. Inventory every table, row count, distinct owner, primary/unique key,
   foreign-key violation and review-history count before import.
3. Build and approve the explicit ownership manifest. Reject ambiguous owner
   mappings and orphan reviews.
4. Import parent rows before child review rows, inside bounded transactions with
   a durable import-batch ID. Preserve original IDs and business keys.
5. Reconcile per owner and table: row counts, canonical content hashes, duplicate
   keys, null/invalid ownership, monetary totals, date ranges, and foreign-key
   checks. Compare the source and target using deterministic canonicalization;
   do not compare only aggregate row counts.
6. Run repository contract tests and concurrent transaction tests against a real
   PostgreSQL instance, including two tenants racing on the same reference.
7. Run backup and isolated restore tests against PostgreSQL and verify tenant
   isolation after restore.
8. Keep SQLite read-only as the rollback source until an explicitly approved
   cutover is complete. Do not enable multi-replica runtime or remove topology
   guards before all consumers and workers have moved.

## Required PostgreSQL contract tests

- Two owners can use the same reference without collision; one owner cannot
  duplicate its own category/reference.
- Two concurrent postings for the same owner/reference result in exactly one
  committed entry and one deterministic duplicate response.
- A failed reserve insert rolls back all associated writes.
- A review for another owner's pending item is rejected by both repository and
  composite foreign key.
- UPDATE and DELETE against either review table fail at the database layer.
- Parent deletion is restricted while review rows exist.
- Settings, summaries, queues and paginated histories never expose another
  owner's rows.
- Import preserves every row and review, including legacy fields and timestamps;
  content-hash reconciliation must pass per owner and table.
- Process restart and concurrent independent connections preserve correctness.

## Current status — not complete

- Repository/schema contract mapping: completed for the three fiscal repository
  families and both shared-file and tenant-shard topologies.
- PostgreSQL relational schema: initial SQL migration added at `finance/postgres_migrations/0001_fiscal_relational_schema.sql` (six normalized tables, owner-scoped keys, composite review FKs, immutable review triggers, and forced RLS policies). This is an unexecuted migration artifact, not a deployed or verified schema.
- PostgreSQL repository adapters: initial implementations added in `finance/postgres_fiscal_repositories.py` for `FiscalReserve`, `FiscalPendingQueue`, and `FiscalDomesticPendingQueue`. They reuse the existing validation/response methods, set transaction-local owner context for RLS, serialize reserve idempotency checks with a transaction advisory lock, and fail closed until schema verification succeeds. The single-user StandaloneRuntime now has an opt-in, host-injected selector through `CONTROLADOR_FISCAL_BACKEND=postgresql`; multi-tenant tenant-shard routing remains SQLite. The adapter-level suite has passed on commit `adb6f73974090ced12fe9f0369c3a40020db50ef`; the later factory-selection test is pending rerun.
- Host/runtime injection: not implemented.
- Legacy + shard export/import: not implemented.
- Ownership manifest and reconciliation: not implemented.
- Real PostgreSQL integration tests: harness now includes adapter-level operations for all three repositories, tenant isolation, composite-FK rejection, and append-only history; awaiting CI execution. Concurrency stress testing is still outstanding.
- PostgreSQL backup/restore drill: not run.
- Production cutover: not authorized; SQLite remains active.

The next implementation step is to execute the new adapter-level integration suite against PostgreSQL 16, resolve any failures, and add concurrent idempotency/review tests. Then build the source export/import and ownership reconciliation protocol. Runtime injection remains blocked until those gates pass. The SQL migration has not yet been executed in this session; syntax, privileges, version compatibility and runtime-role behavior remain unverified. A GitHub Actions PostgreSQL 16 service workflow and tests for the schema plus repository adapters have been added, but no run result exists yet. Do not wire the runtime or claim fiscal migration readiness before adapter, import, reconciliation, concurrency and restore tests pass.


## PostgreSQL schema increment — 30 November 2026

Added `finance/postgres_migrations/0001_fiscal_relational_schema.sql` as the first implementation artifact. It defines normalized relational tables for settings, reserve entries, foreign pending items/reviews and domestic pending items/reviews. Monetary/rate columns use PostgreSQL NUMERIC, review rows are protected by database triggers, composite owner/pending foreign keys preserve ownership, and forced row-level security requires the transaction-local `app.fiscal_owner_id` context.

Important limits:
- The SQL has not yet been executed in this session. A live PostgreSQL contract test now exercises schema creation, runtime-role RLS, cross-owner composite-FK rejection and immutable review triggers; it requires `POSTGRES_TEST_DSN` and is run by the new PostgreSQL 16 GitHub Actions workflow. Until that workflow actually runs successfully, live validation remains pending.
- The migration role/runtime role privilege split and RLS behavior under the actual deployment role still require verification.
- No Python adapters, host injection, source importer, ownership manifest, reconciliation, backup/restore or cutover exist yet.
- SQLite remains the active source of truth and rollback path.


## PostgreSQL repository adapter increment — 30 November 2026

Added `finance/postgres_fiscal_repositories.py` with PostgreSQL-backed subclasses for the three existing fiscal repositories. The adapters reuse the domain validation and response contracts rather than duplicating fiscal business rules. A narrow DB-API compatibility layer translates the SQL placeholder/row behavior used by those repositories, ignores SQLite-only PRAGMA statements, and serializes reserve idempotency checks with a transaction-scoped advisory lock. Each repository operation establishes one opaque `tenant:<sha256>` owner context using transaction-local `app.fiscal_owner_id`; mixed-owner transactions are rejected. Adapters require an attested shared/durable connection factory and explicit schema verification before any repository operation.

The fiscal migration stores ISO timestamp strings in TEXT columns to match the existing repository contract. The PostgreSQL driver is declared in `requirements.txt`.

The live PostgreSQL test now also instantiates all three adapters using a non-owner login role and verifies reserve posting/summary plus foreign and domestic pending-queue isolation. This test is committed but has not run in the available session. Adapter compatibility, transaction behavior, schema SQL, and RLS privileges remain unverified until CI succeeds. The standalone single-user fiscal repositories are now wired through an explicit backend factory; SQLite remains the default and active unless the host sets `CONTROLADOR_FISCAL_BACKEND=postgresql` and injects an attested connection factory. The per-tenant `TenantFiscalStoreFactory` still uses SQLite shards; no multi-tenant PostgreSQL fiscal routing or production cutover has occurred.

### Validation evidence update

GitHub Actions run [46491502603](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46491502603) completed successfully on commit `edcb8c6cb3ed9d2752e739cb54d3a8b3fddde3c6`. Its PostgreSQL 16 job passed the live schema/security test and the adapter-level exercises for all three repositories. Subsequent changes added exact-column verification and cursor handling; reruns for commit `adb6f73974090ced12fe9f0369c3a40020db50ef` were still in progress at the latest inspection. Treat the earlier run as successful evidence for the earlier commit only, not as proof for the latest code.


### Standalone runtime selection boundary

`integration/standalone_runtime.py` accepts a host-injected `fiscal_connection_factory` and uses `CONTROLADOR_FISCAL_BACKEND` to select the backend. The default remains SQLite. PostgreSQL startup fails closed if the factory is missing, the factory does not attest a shared durable database, or any of the three adapters fails schema/RLS verification. The runtime does not execute migrations or copy data. This selector covers the existing single-user fiscal repositories only; per-tenant fiscal shards remain SQLite and the broader runtime retains other SQLite stores and a single-replica guard.

## Export/import implementation and validation update

`finance/fiscal_migration.py` now implements deterministic read-only export for a single owner database and safe discovery of tenant fiscal shards. The exporter checks SQLite integrity and foreign keys, requires all six fiscal tables and owner columns, rejects mixed/invalid owners and symlinks, and produces per-table counts/content hashes plus an aggregate snapshot hash.

The same module now imports a validated snapshot into PostgreSQL in one transaction under transaction-local RLS owner context. It imports parent rows before review children, uses conflict-safe inserts, and then compares the complete owner partition's row counts and canonical content hashes. Re-import of an identical snapshot is idempotent; any mismatch aborts the transaction.

Validation evidence:
- [General CI run 46492396980](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46492396980) passed the full test suite, including the SQLite export tests and updated runtime backend-selection test, on commit `1f7a55dc08316473dbc496385e8b3be8772a5bf5`.
- [PostgreSQL 16 run 46492630305](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46492630305) passed the live PostgreSQL import, repeated import/idempotency, and post-import repository readback test on commit `1850ca31ee65735cead4252c44fe0be23bd89292`.

Remaining gates: export the actual configured shared SQLite database and every tenant shard, verify complete owner manifests, store durable import receipts, reconcile source/target snapshots, test concurrent cutover behavior, perform encrypted backup/restore, and only then authorize a controlled production cutover. No production data has been migrated; SQLite remains the default.

### Durable import receipt

The migration now includes `fiscal_migration_import_receipts`, protected by the same forced owner RLS policy. The importer writes an owner/hash-keyed JSONB manifest receipt in the same transaction after the six fiscal data tables reconcile. A repeated import leaves one receipt and verifies its manifest/source kind. The live PostgreSQL integration test checks this receipt. This latest receipt-table revision is awaiting its own CI rerun.

### Global owner manifest and resumable import

`export_fiscal_sources` now combines the shared fiscal database and discovered tenant shards into one deterministic owner manifest, rejecting duplicate owners across sources. `import_fiscal_sources` validates that manifest and imports each owner snapshot in a separate atomic transaction. Per-owner durable receipts make the operation safely resumable after partial failure; the coordinator does not claim a single distributed transaction across every owner.

The import-receipt table is append-only at the database layer. PostgreSQL adapters verify its RLS policy and immutability trigger before reporting schema readiness. PostgreSQL 16 run [46493345777](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46493345777) passed receipt persistence and immutability tests. The global coordinator's latest live test is awaiting its CI result.
