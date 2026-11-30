# SQLite consumer migration inventory

Date: 30 November 2026  
Branch: `fix/six-visible-areas-memory-capability`

## Purpose and migration rule

This document inventories the SQLite persistence boundaries constructed or wired by
`integration/standalone_runtime.py`. It is a migration map, not a claim that any
store has already moved to PostgreSQL.

A replacement must preserve the repository's observable contract: owner/tenant scope,
idempotency, uniqueness, append-only rules, transaction atomicity, lease fencing,
ordering/pagination, retention, restart recovery and backup semantics. A shared
backend must use server-side transactions and database constraints; implementing a
method with a read-modify-write JSON blob is not an acceptable substitute.

No migration may run against the live runtime until a versioned migration plan,
consistent snapshot, dry-run import, row-count and content-hash reconciliation,
tenant-isolation tests, rollback plan and backup/restore drill are complete.
Do not remove the SQLite topology guard until every active repository and worker
has moved to shared storage and multi-process tests pass.

## Runtime-created SQLite database identities

The 14 directly constructed runtime databases (excluding the externally injected
economic-calendar store) are listed below. Several repositories intentionally share
one physical file; those repositories must be migrated as one transaction boundary
or through an explicit cross-domain consistency design.

| Database file | Consumers | Scope and critical contract | Migration priority |
|---|---|---|---|
| `fiscal-reserve.sqlite3` | `FiscalReserve`, `FiscalPendingQueue`, `FiscalDomesticPendingQueue`, `migrate_fiscal_schema` | Owner-scoped Brazilian/exterior reserve settings, realized results, pending queues and review history. Atomic multi-row writes, owner-scoped foreign keys/uniqueness, review references and fiscal schema upgrades. | P0 — one coherent fiscal domain |
| `tenant-state.sqlite3` | `SQLiteTenantStorage`, `TenantScopedEcosystemState`, provider-connection registry, tenant decision memory, notification dispatcher | Tenant + subject keyed JSON state; five atomic list/index mutation operations. PostgreSQL composition seam exists, but host injection and live DB validation remain absent. | P0 — first shared-store pilot |
| `ecosystem-state.sqlite3` | `EcosystemStateStore`, `LearningStateStore`, legacy notification/preferences state | Key/value JSON upsert; preferences and notification snapshots. Current key is global to one runtime, not intrinsically tenant-scoped. Requires explicit ownership model before multi-user migration. | P1 — resolve ownership semantics first |
| `tenant-ctrader-oauth-state.sqlite3` | `TenantOAuthStateVault` | Tenant/subject/connection-bound hashed OAuth state, one-time consumption, expiry and transactional consume semantics. | P0 — security-sensitive |
| `tenant-ctrader-oauth-tokens.sqlite3` | `TenantOAuthTokenVault` | Tenant/subject/connection token ciphertext, key ID and provider binding; encryption AAD binds owner, connection and provider. KMS-backed cipher required; never migrate plaintext. | P0 — security-sensitive |
| `tenant-mt5-relay-tokens.sqlite3` | `TenantMT5RelayTokenVault` | Tenant/subject-owned relay credentials, references and token lifecycle. Preserve encrypted-secret boundary and connection ownership checks. | P0 — security-sensitive |
| `tenant-tradingview-webhook-secrets.sqlite3` | `TenantTradingViewWebhookVault` | Tenant/subject/connection webhook secret hashes and verification. Preserve constant-time validation and secret rotation semantics. | P0 — security-sensitive |
| `tenant-tradingview-alerts.sqlite3` | `TenantTradingViewAlertInbox` | Tenant-scoped alert inbox, event identity/deduplication and callback publication. Inbox commit must precede downstream notification publication; preserve replay/idempotency. | P1 |
| `tenant-signal-evidence.sqlite3` | `TenantSignalEvidenceStore`, `TenantSignalOutcomeStore`, `TenantStrategyTrialLedger`, `TenantOperationLearningStore`, `TenantMarketSnapshotStore` | Shared tenant/subject evidence journal, outcomes, immutable strategy trials/assessments, post-operation learning and market snapshots. Append-only/hash/idempotency constraints and cross-table outcome transitions. Must migrate as a single domain or preserve explicit cross-domain transaction guarantees. | P0 — high-integrity learning/evidence |
| `notification-outbox.sqlite3` | `PersistentNotificationOutbox`, `NotificationOutboxWorker` | Durable outbox, claim/ack/retry/dead-letter behavior, lease ownership and attempt limits. Claim and lease fencing must be atomic across workers; process-local locks are insufficient. | P0 — required before distributed workers |
| `decision-memory.sqlite3` | `DecisionStore` | Ordered decision records and outcome updates. Current implementation is optional/fail-soft SQLite and can return empty/in-memory behavior when persistence is unavailable. Must define tenant ownership and durability/error semantics before migration. | P1 |
| `market-timeframe-monitor.sqlite3` | `MarketTimeframeMonitor` | Subscription and cycle state keyed by tenant/subject/symbol/timeframe; result history keyed by candle. Preserve deterministic candle idempotency and single-owner routing. | P0 — worker coordination |
| `tenant-connection-timeframe-monitor.sqlite3` | `TenantConnectionTimeframeMonitor` | Per-tenant connection subscriptions, cycle/result history and expiring leases with owner tokens. Lease claim/renew/release must be transactionally fenced across hosts. | P0 — worker coordination |
| `assistant-conversations.sqlite3` | `AssistantConversationStore` | Owner-scoped conversation metadata and message history; append/delete operations validate owner. Preserve isolation, ordered history and atomic conversation/message writes. | P1 |

## Additional SQLite stores supplied or constructed conditionally

These are not counted in the 14 direct runtime-created files above, but they are
part of the full runtime persistence surface and must not be omitted:

- `economic-calendar.sqlite3`: supplied by the injected calendar store/worker;
  publisher-scoped append-only observations, source identity and revisions.
- `news-evidence.sqlite3`: conditionally built from trusted environment source
  configuration; owner-scoped evidence, duplicate handling and restart continuity.
- Per-tenant fiscal shard databases under `tenant-fiscal/`: created by
  `TenantFiscalStoreFactory`; opaque owner-derived shard names, fiscal migrations
  and tenant-specific repositories. Consolidation requires collision-free tenant
  key mapping and tenant-aware uniqueness.
- Optional `tenant-forecast-audit.sqlite3` and `security-audit.sqlite3` stores
  when configured. Their absence is currently allowed by readiness/backup policy.

## Cross-cutting contracts discovered

1. **Ownership:** some tables use `owner_id`; newer domains use
   `(tenant_id, subject_id)`. Migration must map trusted identity only; never infer
   ownership from request-supplied IDs or data payloads.
2. **Transactions:** fiscal writes and OAuth state/token operations use explicit
   transactions; monitors and outbox use `BEGIN IMMEDIATE` for claims/state
   transitions. PostgreSQL equivalents need row locks/unique constraints and
   serializable or carefully scoped transactions where required.
3. **Uniqueness/idempotency:** preserve composite keys, unique event IDs,
   deduplication fingerprints, immutable record hashes and conflict detection.
4. **Leases:** monitor/outbox leases require owner-token fencing; a timestamp alone
   cannot prevent a stale worker from acknowledging a lease acquired by another.
5. **Append-only evidence:** strategy trials, market snapshots and learning evidence
   reject mutation/deletion in SQLite. PostgreSQL must enforce equivalent database
   constraints/triggers, not only application checks.
6. **Secrets:** token ciphertext and key IDs must migrate with KMS envelope-key
   continuity; webhook hashes and OAuth state digests are not interchangeable with
   plaintext secrets.
7. **Backup/recovery:** a database is not migrated until off-host backup, restore
   validation, retention and recovery-point objectives are demonstrated.
8. **No silent fallback:** production shared-backend selection must fail startup
   when a required repository adapter is absent or not ready. No repository may
   quietly switch to local SQLite or in-memory mode in production.

## Execution order

1. Complete tenant-state PostgreSQL host wiring and live schema/transaction tests.
2. Move the fiscal domain coherently, including the shared legacy fiscal file and
   per-tenant fiscal shards; validate owner isolation and review/queue atomicity.
3. Move security-sensitive provider vaults with KMS-backed envelope encryption.
4. Move evidence/learning/snapshot repositories with append-only constraints and
   checksum reconciliation.
5. Move notification outbox and timeframe monitors with distributed lease fencing.
6. Move assistant conversations, decision memory and ecosystem preference state
   after tenant ownership semantics are explicit.
7. Move news/calendar evidence and optional audit/forecast stores.
8. Only after all active consumers move: enable multi-replica topology, run
   concurrent multi-host tests, perform restore drill, then remove SQLite topology
   guard in a separately reviewed change.

## Current verified boundary

- This inventory is based on the constructors and repository wiring in
  `integration/standalone_runtime.py` and the repository implementations listed
  above.
- The 14-file count excludes the externally injected calendar store and separately
  managed per-tenant fiscal shards; conditional news and audit stores are also
  separately tracked.
- No data export/import, PostgreSQL production adapter injection, live PostgreSQL
  transaction test, multi-host lease test, or production cutover is claimed.
- Existing SQLite databases remain the active runtime persistence and the
  single-replica topology guard remains mandatory.

## Fiscal PostgreSQL contract

The detailed table, ownership, transaction, import, reconciliation and PostgreSQL
acceptance contract for the fiscal domain is maintained in
[`FISCAL_POSTGRES_MIGRATION_CONTRACT.md`](FISCAL_POSTGRES_MIGRATION_CONTRACT.md).
It explicitly covers both the shared legacy fiscal database and the per-tenant
SQLite shards; neither population has been migrated or cut over.

## Migration implementation status update — 30 November 2026

### Fiscal databases
- Read-only deterministic export, shared+tenant-shard owner manifest, atomic PostgreSQL import, per-owner reconciliation and append-only import receipts are implemented and have passed PostgreSQL 16 integration tests.
- Actual production SQLite sources have not yet been exported; no live data cutover has occurred.

### Tenant state
- The `tenant-state.sqlite3` scoped `tenant_state` table now has a deterministic exporter and PostgreSQL importer, per-tenant/subject reconciliation, durable append-only receipts, and live PostgreSQL RLS tests.
- `tenant_state_legacy_unscoped` causes export to stop for manual review; it is never silently discarded.
- PostgreSQL schema migration is separate from runtime startup. SQLite remains default and no actual production tenant-state database has been migrated.

### Remaining SQLite consumers
The remaining inventory items (ecosystem/learning state, OAuth and relay vaults, webhook secrets/inboxes, signal evidence/outcomes/strategy trials/operation learning/market snapshots, notification outbox, decision memory, timeframe monitors, assistant conversations, economic calendar/news evidence, fiscal/security audit stores) still require per-store schema and invariant analysis, export/import adapters, ownership mapping, reconciliation, and recovery tests. They are not considered migrated by the fiscal or tenant-state work above.


## Provider credential migration contract — 30 November 2026

The detailed security, relational schema, RLS/role, transaction, migration, reconciliation and acceptance contract for the P0 cTrader OAuth state/token vaults and MT5 relay token vault is maintained in [PROVIDER_CREDENTIAL_POSTGRES_MIGRATION_CONTRACT.md](PROVIDER_CREDENTIAL_POSTGRES_MIGRATION_CONTRACT.md). This is a design contract only: no PostgreSQL provider-vault adapters, production KMS provisioning, credential export, or cutover are claimed. SQLite remains active.
