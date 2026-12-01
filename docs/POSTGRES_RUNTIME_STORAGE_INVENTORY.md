# Standalone runtime persistence inventory

This inventory is based on the current `integration/standalone_runtime.py` composition. It describes the backend actually selected by the runtime, not merely adapters or PostgreSQL tables that exist elsewhere.

## Current composition

| Domain / component | Runtime construction | Current default | Injection point | Status |
|---|---|---|---|---|
| Fiscal reserve + domestic/foreign pending queues | Primary repositories resolved through `TenantFiscalStoreFactory` when `tenant_fiscal_storage` is injected; legacy SQLite fallback otherwise | Legacy `fiscal-reserve.sqlite3` in local compatibility mode; shared PostgreSQL contract when `CONTROLADOR_TENANT_FISCAL_POSTGRES_ENABLED` is selected | Primary and tenant repositories now resolve through the same `TenantFiscalStoreFactory` and adapter in shared mode | Live PostgreSQL repository and migration integration coverage passed in CI run 46533939465; the controlled per-owner SQLite export/import tool creates a consistent snapshot + SHA-256 manifest, validates owner scope, imports idempotently, rejects conflicting rows, and reconciles the complete target owner slice in one transaction. Runtime auto-migration remains disabled; PostgreSQL pg_dump/pg_restore sandbox drill passed in CI run 46539916068, while AWS S3/KMS production restore remains unverified |
| Ecosystem preferences | `EcosystemStateStore` / `TenantBoundEcosystemStateStore` | `ecosystem-state.sqlite3` by default | `ecosystem_state_storage`; `CONTROLADOR_ECOSYSTEM_STATE_POSTGRES_ENABLED` (requires tenant-state flag) | Explicit single-user SQLite-to-tenant migration, tenant-bound runtime adapter and runbook added for preferences/notification history. Live PostgreSQL tests cover owner binding, idempotency, cross-tenant isolation and rollback; flags remain off pending provider attestation and cutover |
| Tenant state | `SQLiteTenantStorage` or `PostgresTenantStorage` -> `TenantScopedEcosystemState` | `tenant-state.sqlite3` by default | `tenant_state_storage`; `CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED` | PostgreSQL adapter initializes its schema before use; tenant+subject-scoped SQLite export/import is implemented with SHA-256 manifest, source preservation, idempotent import, conflict detection, full owner-slice reconciliation, and transaction rollback. Live PostgreSQL integration tests passed in CI run 46533939465. Operator runbook: `docs/operations/tenant-state-sqlite-postgres-migration.md`. Shared durability still depends on a real attested provider; current environment factory is not production-durable |
| Timeframe cycle state | `TenantTimeframeCycleStore` | Reuses tenant storage unless separate adapter supplied | `tenant_timeframe_cycle_storage` | Injectable; separate adapter contract not verified by runtime tests |
| Provider connections | `TenantProviderConnectionRegistry` | Reuses tenant storage | `tenant_provider_connection_storage` | Injectable; requires atomic list contract |
| cTrader OAuth state/tokens | `TenantOAuthStateVault`, `TenantOAuthTokenVault` | Separate SQLite files | Dedicated PostgreSQL adapters and paired flags `CONTROLADOR_TENANT_OAUTH_STATE_POSTGRES_ENABLED` + `CONTROLADOR_TENANT_OAUTH_TOKENS_POSTGRES_ENABLED` | Owner-scoped migration copies encrypted ciphertext without decrypting; live PostgreSQL migration tests passed in CI run 46539916068; production key availability and cutover remain pending |
| MT5 relay tokens | `TenantMT5RelayTokenVault` | Local SQLite by default | `tenant_mt5_relay_token_storage`; `CONTROLADOR_TENANT_MT5_RELAY_TOKENS_POSTGRES_ENABLED` | Dedicated adapter is wired; owner-scoped migration copies token hashes only; live PostgreSQL migration tests passed in CI run 46539916068 |
| TradingView webhook secrets and alerts | `TenantTradingViewWebhookVault`, `TenantTradingViewAlertInbox` | Separate SQLite files | Dedicated PostgreSQL adapters; paired flags `CONTROLADOR_TENANT_TRADINGVIEW_WEBHOOK_POSTGRES_ENABLED` + `CONTROLADOR_TENANT_TRADINGVIEW_ALERTS_POSTGRES_ENABLED` | Owner-scoped migration copies secret hashes and sanitized alert events; live PostgreSQL migration tests passed in CI run 46539916068 |
| Signal evidence and outcomes | `TenantSignalEvidenceStore`, `TenantSignalOutcomeStore` | `tenant-signal-evidence.sqlite3` | `tenant_signal_evidence_storage` | Owner-scoped research migration implemented and live PostgreSQL tested; runtime still uses the generic timeframe compatibility adapter, not a dedicated domain adapter |
| Strategy trials | `TenantStrategyTrialLedger` | Shares signal-evidence SQLite file | `tenant_strategy_trial_storage` | Owner-scoped migration and live PostgreSQL test passed; runtime still uses generic compatibility storage |
| Operation learning | `TenantOperationLearningStore` | Shares signal-evidence SQLite file | `tenant_operation_learning_storage` | Owner-scoped migration, hash-chain validation and live PostgreSQL test passed; runtime still uses generic compatibility storage |
| Market snapshots | `TenantMarketSnapshotStore` | Shares signal-evidence SQLite file | `tenant_market_snapshot_storage` | Owner-scoped migration and live PostgreSQL test passed; runtime still uses generic compatibility storage |
| Tenant fiscal repositories | `TenantFiscalStoreFactory` | Per-owner sharded SQLite when no adapter is supplied | `tenant_fiscal_storage`; `CONTROLADOR_TENANT_FISCAL_POSTGRES_ENABLED` | In shared mode the primary fiscal reserve and tenant repositories use the same adapter instance and opaque tenant/subject owner key |
| Tenant notification outbox | `TenantNotificationDispatcher` + worker; ecosystem notifications are routed into this boundary | SQLite-backed by default | `tenant_notification_outbox`; `CONTROLADOR_TENANT_NOTIFICATION_OUTBOX_POSTGRES_ENABLED` | PostgreSQL implementation has tenant/subject scope, idempotency, leases and `SKIP LOCKED`; worker wiring is enabled only through explicit flag |
| Legacy general notification outbox | `PersistentNotificationOutbox` / `PostgresPersistentNotificationOutbox` | `notification-outbox.sqlite3` in local compatibility mode | `notification_outbox`; `CONTROLADOR_SYSTEM_NOTIFICATION_OUTBOX_POSTGRES_ENABLED` | System-global PostgreSQL schema, adapter, complete SQLite migrator and runbook added without tenant reassignment. Live PostgreSQL tests cover in-flight lease reset, idempotency, delivery fencing and conflict rollback; flag remains off pending provider attestation and delivery cutover |
| Decision memory | `TenantScopedDecisionMemory` via `EcosystemService` | `tenant-state.sqlite3` by default; tenant/subject-scoped indexed records | `tenant_decision_memory_storage`; `CONTROLADOR_DECISION_MEMORY_POSTGRES_ENABLED` | Atomic indexed insert plus atomic compare-and-swap for manual outcomes; PostgreSQL live integration tests passed in CI run 46533939465, including duplicate concurrency, recovery, and execution-authority denial; tenant-state migration runbook covers the indexed state slice; legacy global SQLite history remains separate and is not migrated |
| Learning area state | `LearningStateStore(TenantEcosystemLearningStateStore)` | `tenant-state.sqlite3` through `SQLiteTenantStorage` by default; tenant/subject-scoped JSON key | Uses `tenant_state_storage` when injected | Tenant-scoped backend wired; domain schema validation remains in `LearningStateStore`; legacy global learning records are intentionally not auto-imported |
| News evidence | `NewsEvidenceCorroborator` + `SQLiteNewsEvidenceStore` / `PostgresNewsEvidenceStore` | `news-evidence.sqlite3` by default | `news_evidence_storage`; `CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED` | Owner-scoped append-only migrator, payload identity validation, conflict/rollback tests and runtime flag wiring added; live PostgreSQL validation pending on current CI |
| Economic calendar | `SQLiteEconomicCalendarStore` in environment factory | `economic-calendar.sqlite3` | `economic_calendar_store`; `CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED` | Global append-only SQLite-to-PostgreSQL migrator and runbook added; live migration tests are registered in CI; runtime still uses generic timeframe compatibility storage |
| Generic market timeframe monitor | `MarketTimeframeMonitor` | `market-timeframe-monitor.sqlite3` | `market_timeframe_storage`; `CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED` | Owner-scoped migrator/runbook added for watches/results; live PostgreSQL tests are registered for idempotency, owner isolation, omitted ephemeral leases and transaction rollback. Runtime uses shared compatibility adapter; post-restart cycle composition remains a cutover gate |
| Per-connection timeframe monitor | `TenantConnectionTimeframeMonitor` | `tenant-connection-timeframe-monitor.sqlite3` | `tenant_connection_timeframe_storage`; `CONTROLADOR_ACCOUNT_TIMEFRAME_POSTGRES_ENABLED` | Owner-scoped migration/runbook and live PostgreSQL test cover watches, candle results, delivery outbox, lease reset, idempotency, isolation and rollback. Runtime still uses shared compatibility adapter; deployed restart/concurrency proof remains a cutover gate |
| Assistant conversations | `AssistantConversationStore` / `PostgresAssistantConversationStore` | `assistant-conversations.sqlite3` by default | `assistant_conversation_storage`; `CONTROLADOR_ASSISTANT_CONVERSATIONS_POSTGRES_ENABLED` | Runtime passes trusted TenantContext; both stores use the same tenant+subject owner digest; legacy and tenant-context SQLite histories have an explicit migrator and live PostgreSQL test |

## Composition blockers to resolve before enabling PostgreSQL

1. The environment factory still constructs one `PostgresTenantConnectionTimeframeStorage` for fiscal, snapshots, strategy trials, operation learning, account timeframe, generic timeframe and economic calendar. Live migration tests prove the data import contract, not full dedicated runtime adapter behavior. Each repository contract still needs explicit composition, tenant-isolation, rollback, concurrency and restart tests before its flag can be enabled.
2. With `CONTROLADOR_TENANT_FISCAL_POSTGRES_ENABLED`, the primary fiscal reserve and its domestic/foreign queues now resolve from the same `TenantFiscalStoreFactory` as tenant repositories. Without that explicit flag, the existing single-owner SQLite database remains active; no legacy records are reassigned or automatically imported. The manual per-owner migration primitive is `core/tenant_fiscal_sqlite_postgres_migration.py`; it does not run at startup and does not delete SQLite sources. Its live PostgreSQL integration tests passed in CI run 46533939465. PostgreSQL-native fiscal backup/restore is still a deployment prerequisite.
3. The tenant notification outbox now receives ecosystem notifications, restores the notification center from the tenant inbox after restart, preserves legacy local single-user notifications as read-only history without importing them, and has a PostgreSQL implementation with explicit runtime selection. When that tenant-aware adapter is injected, the runtime disables the legacy global SQLite outbox and its non-tenant worker to avoid duplicate delivery; the legacy path remains for local compatibility mode.
4. Decision memory now requires atomic indexed insertion and atomic compare-and-swap for outcomes. Live PostgreSQL integration tests passed in CI run 46533939465. The tenant-state migration runbook covers only the tenant+subject state slice and indexed decision-memory keys; legacy global `DecisionStore` history remains separate and is not migrated. Legacy `DecisionStore` history remains separate and is not migrated or assigned to the local tenant.
5. `TenantSignalOutcomeStore` relies on the same evidence storage instance for atomic resolution. Any future PostgreSQL adapter must provide the complete evidence + outcome contract, not only CRUD for evidence rows.
6. The runtime's single-replica topology guard and SQLite backup scheduler are still part of the active composition. Do not claim multi-replica readiness until worker coordination and backup/restore are independently proven.

## Required proof for each migrated domain

For each row moved to PostgreSQL, add a runtime-composition test that:
- initializes the real runtime composition with that specific adapter;
- asserts the selected adapter identity for the repository (not just a feature flag);
- writes and reads a record using two distinct tenant/subject contexts and proves no cross-scope visibility;
- verifies rollback on an induced failure and atomic uniqueness under concurrent writers;
- closes and reconstructs the runtime and verifies the committed record survives;
- confirms the SQLite file for that domain was not silently created or written.

Do not enable production durability attestation until all applicable rows pass those tests and a native PostgreSQL backup/restore drill is recorded.

## Safety constraints

- SIMULAÇÃO remains the default.
- REAL remains disabled.
- No order submission, broker execution, or movement of funds is enabled by persistence work.
- CI run 46539916068 passed the real PostgreSQL TLS pg_dump/pg_restore sandbox drill, but that is not an AWS S3/KMS production restore rehearsal.
- This document does not certify production readiness or AWS/production backup/restore.


## Controlled fiscal migration primitive

`TenantFiscalSQLitePostgresMigrator` in `core/tenant_fiscal_sqlite_postgres_migration.py`
is an explicit operator-invoked migration primitive, not runtime startup behavior.

- Exports a consistent SQLite online-backup snapshot without modifying or deleting the source.
- Writes a manifest containing the tenant/subject opaque owner key, snapshot size and SHA-256, per-table row counts, primary keys and row hashes.
- Revalidates the snapshot and manifest before import; refuses owner mismatch, missing tables, invalid SQLite integrity, foreign-key violations, and altered snapshots.
- Imports only into the pre-provisioned shared PostgreSQL fiscal tables, using one database transaction.
- Existing rows with the same primary key must be byte-value equivalent after type normalization; divergent rows abort the import.
- Reconciles the complete target owner slice against every source table before commit; extra or missing target rows abort the transaction.
- A failed import rolls back all writes in that transaction. The SQLite source and exported snapshot remain intact. No post-commit destructive rollback is provided; fiscal review history is append-only.
- The implementation is not wired to runtime flags and does not attest production durability. Do not enable PostgreSQL or begin production migration until the live integration tests, backup/restore drill, and operator-approved sandbox rehearsal pass.


## Tenant state and decision-memory migration

`TenantStateSQLitePostgresMigrator` in `core/tenant_state_sqlite_postgres_migration.py` now has an operator runbook at `docs/operations/tenant-state-sqlite-postgres-migration.md`. The runbook documents trusted owner resolution, provider prerequisites, snapshot/manifest validation, idempotent import, conflict handling, transaction rollback, reconciliation, and cutover gates. Live PostgreSQL integration tests passed in CI run 46533939465. This is not a production migration: the environment connection factory still reports `production_durable=False`, feature flags remain off, and no provider attestation or restore drill has been completed.


## Conversation and notification history migrations

- Legacy assistant conversation migration is implemented in
  `assistant/legacy_conversation_postgres_migration.py`. It exports the
  selected legacy subject's conversations/messages to a SHA-256-bound snapshot,
  binds them to one trusted tenant+subject context, imports transactionally,
  rejects conflicting metadata/history, supports idempotent re-import, and
  preserves the SQLite source.
- Important identity limitation: legacy conversations contain only a subject
  digest and no tenant ID. The migration is permitted only for a verified
  single-user legacy source with an explicitly established tenant binding.
  Never fan the same legacy file out to multiple tenants.
- Tenant notification inbox/outbox migration is implemented in
  `core/tenant_notification_outbox_sqlite_postgres_migration.py`. It migrates
  the selected tenant+subject inbox and all delivery states, validates
  snapshot ownership/hash/size, imports transactionally, rejects conflicts and
  target-only rows, and preserves source data.
- Live PostgreSQL tests are registered in CI:
  `security.test_postgres_legacy_conversation_migration` and
  `security.test_postgres_tenant_notification_outbox_migration`. The tests
  cover owner scoping, idempotent re-import, source preservation, and rollback
  on conflicts. Their result must be checked on the latest commit before
  describing these paths as CI-validated.
- Operator procedure:
  `docs/operations/assistant-conversations-notification-outbox-migration.md`.
- Neither migration has been executed against production data. PostgreSQL
  runtime flags remain disabled; SQLite remains the active default until
  OIDC, provider attestation, AWS backup publication, isolated restore, and
  approved cutover are complete.


## Evidence, snapshots, strategy trials, and operation learning

- Added `analysis/tenant_research_ledger_sqlite_postgres_migration.py` for
  owner-scoped migration of signal evidence/outcomes, market snapshots,
  strategy experiment locks/trials/robustness assessments, and operation
  learning locks/journal.
- The migrator explicitly accepts the four separate SQLite source files used
  by the runtime; it does not assume the domains share one SQLite database.
- It exports a SHA-256-bound snapshot, filters every source table by trusted
  tenant+subject, preserves immutable record hashes, preserves operation
  learning chain order by recorded timestamp, normalizes SQLite boolean fields
  for PostgreSQL, and imports all domains in one transaction. It rejects
  conflicts, duplicate source keys, and target-only owner rows.
- Live PostgreSQL integration coverage is registered in
  `security.test_postgres_tenant_research_ledger_migration`; its outcome must
  be confirmed on the latest CI run before calling the migration validated.
- Operator procedure:
  `docs/operations/tenant-research-ledgers-sqlite-postgres-migration.md`.
- No production research data has been migrated. Runtime flags remain disabled
  until real provider attestation, OIDC, AWS backup publication, isolated
  restore, and cutover evidence are complete.


## OIDC role permissions

- `PostgresTenantMembershipStore.roles_for` now returns the current role set
  only for an active tenant+subject membership.
- `OIDCIdentityMiddleware` requires both active membership and role resolution,
  fails closed when roles are missing/invalid, and injects verified roles only
  after JWT and membership checks.
- The standalone analyst API now applies least-privilege route policy for
  viewer, member, operator, and admin. Viewer is read-only except analysis and
  assistant-query actions; provider-connection and market-monitor subscription
  mutations require operator/admin.
- Tests cover role injection, route-level role decisions, and live PostgreSQL
  membership role reads/revocation. The deployed IdP, tenant provisioning,
  issuer/JWKS configuration, and production permission rehearsal remain
  deployment gates.
- Operator procedure: `docs/operations/oidc-tenant-role-permissions.md`.


### Additional notification history still pending

The legacy `notification-outbox.sqlite3` / `PersistentNotificationOutbox`
is global and has no tenant_id or subject_id columns. It is deliberately not
included in the tenant-scoped notification migrator. Its historical payloads
need recipient ownership classification and a separately reviewed destination
contract. Preserve the file; do not assign those rows to a tenant by inference.
Therefore the new tenant inbox/outbox migration does not yet mean every legacy
notification history has been migrated.


Conversation runtime alignment: remote conversation routes and
`EcosystemAssistant.ask_tenant` now pass the trusted `TenantContext` object
into both SQLite and PostgreSQL conversation stores. Both stores derive the
same unambiguous JSON tenant+subject owner digest; the migration imports legacy
subject-only rows plus only the selected tenant-context slice. The live
conversation migration test asserts the migrated history is visible through
the exact PostgreSQL store used by runtime and remains invisible to another
tenant with the same subject string.


## OAuth, relay, webhook credentials and TradingView alerts

- Added `integration/tenant_credentials_sqlite_postgres_migration.py` for the
  five separate cTrader OAuth state/token, MT5 relay token, TradingView webhook
  secret, and TradingView alert SQLite stores.
- The migrator preserves tenant+subject scope, copies encrypted OAuth
  `ciphertext_b64` and `key_id` without decrypting, copies only hashed relay
  and webhook secrets, omits consumed/expired OAuth state, and migrates alert
  payloads as JSON. All five owner slices share one PostgreSQL transaction,
  SHA-256 snapshot manifest, idempotent re-import, conflict detection, and
  rollback.
- Live PostgreSQL tests are registered in
  `security.test_postgres_tenant_credentials_migration`; confirm the latest
  CI result before calling this path validated.
- Operator procedure:
  `docs/operations/tenant-credentials-sqlite-postgres-migration.md`.
- No production credentials have been migrated. The target key IDs must remain
  decryptable by the target vault, and runtime flags remain disabled until
  provider attestation, OIDC, AWS backup/restore and runtime cutover gates pass.


Runtime wiring for the credential adapters is now explicit and fail-closed:
- `CONTROLADOR_TENANT_OAUTH_STATE_POSTGRES_ENABLED` and
  `CONTROLADOR_TENANT_OAUTH_TOKENS_POSTGRES_ENABLED` must be enabled together.
- `CONTROLADOR_TENANT_MT5_RELAY_TOKENS_POSTGRES_ENABLED` selects MT5 relay
  token persistence.
- `CONTROLADOR_TENANT_TRADINGVIEW_WEBHOOK_POSTGRES_ENABLED` and
  `CONTROLADOR_TENANT_TRADINGVIEW_ALERTS_POSTGRES_ENABLED` must be enabled
  together.
- `StandaloneRuntime.from_environment` wires the matching PostgreSQL
  adapters only after obtaining the attested shared connection factory.
  Constructor/wiring tests assert the pair constraints and adapter selection.
  Flags remain off by default.


## Economic calendar history

- Added `integration/economic_calendar_sqlite_postgres_migration.py` for the
  global append-only economic-calendar observations table. It preserves
  publisher/event/observation identity, validates SQLite integrity and
  SHA-256-bound snapshot metadata, imports idempotently, rejects conflicting
  and target-only observations, and rolls back on conflict.
- Live PostgreSQL tests cover multiple observations/revisions, idempotent
  re-import, conflict rollback, and source preservation. They are registered
  in `security.test_postgres_economic_calendar_migration`.
- Operator procedure:
  `docs/operations/economic-calendar-sqlite-postgres-migration.md`.
- The calendar is global market context, not tenant data. Its PostgreSQL
  runtime flag remains off until migration, provider attestation and runtime
  cutover are separately approved.


## Per-connection timeframe monitor history

- Added `TenantConnectionTimeframeSQLitePostgresMigrator` for tenant+subject
  watch definitions, candle analysis results and the per-connection notification
  outbox. It clears stale worker lease tokens in the exported snapshot while
  preserving attempts and terminal delivery state; ephemeral processing leases
  are intentionally omitted.
- The importer is owner-scoped, idempotent, conflict-detecting and transactional.
  Live PostgreSQL tests are registered in
  `security.test_postgres_tenant_connection_timeframe_migration`.
- Operator procedure:
  `docs/operations/tenant-connection-timeframe-sqlite-postgres-migration.md`.
- Runtime selection uses the existing `CONTROLADOR_ACCOUNT_TIMEFRAME_POSTGRES_ENABLED`
  flag and shared compatibility adapter. Dedicated repository composition and
  post-restart cycle validation remain cutover gates.


## Generic market timeframe migration

`MarketTimeframeSQLitePostgresMigrator` in
`integration/market_timeframe_sqlite_postgres_migration.py` now exports and
imports the tenant+subject slices of `market_timeframe_watch_v2` and
`market_timeframe_results_v2`. Processing leases are intentionally omitted.
The importer verifies the SHA-256/size manifest, owner binding, duplicate keys,
conflicts and target-only rows, then reconciles both tables in one transaction.
The source SQLite database is preserved.

The operator procedure is
`docs/operations/market-timeframe-sqlite-postgres-migration.md`; live
PostgreSQL integration coverage is
`security/test_postgres_market_timeframe_migration.py` and is now part of the
CI live PostgreSQL test command. The current CI run must pass before this new
path is called validated. Runtime remains SQLite-first until the complete
provider, identity, backup/restore and cutover gates are satisfied.


## News evidence

- Added `TenantNewsEvidenceSQLitePostgresMigrator` for append-only evidence
  records, preserving publisher/source identity, fingerprints, timestamps,
  classification, corroboration state and limitations.
- Snapshot and import are tenant+subject scoped, SHA-256 validated,
  idempotent, conflict detecting and transactional. Payload identity must match
  evidence_id/source_id/fingerprint.
- Runtime adapter is wired through
  `CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED` and uses the configured local
  service identity. It remains disabled by default.
- Live PostgreSQL tests are registered in
  `security.test_postgres_tenant_news_evidence_migration`; current CI must pass
  before this migration is considered validated.
- Runbook:
  `docs/operations/tenant-news-evidence-sqlite-postgres-migration.md`.


## System-global notification outbox migration

The legacy `notification-outbox.sqlite3` queue is now preserved as a separate
system-global resource, not assigned to any tenant. Its PostgreSQL schema is
`controlador_system_notification_outbox`; implementation is
`core/postgres_notification_outbox.py`, migration is
`core/notification_outbox_sqlite_postgres_migration.py`, and operator
procedure is `docs/operations/system-notification-outbox-sqlite-postgres-migration.md`.
The runtime flag
`CONTROLADOR_SYSTEM_NOTIFICATION_OUTBOX_POSTGRES_ENABLED` is off by default
and cannot be combined with the tenant notification outbox flag. Live
PostgreSQL tests are registered in
`security.test_postgres_system_notification_outbox_migration`; confirm the
latest CI run before calling this migration validated.


## Generic market timeframe history

- Added `MarketTimeframeSQLitePostgresMigrator` for owner-scoped v2 watches and
  candle results. The migrator verifies any legacy pre-tenant watch/result rows
  were first mapped exactly into v2 for the trusted local single-user context;
  it refuses export if any legacy row is missing or conflicts.
- Processing leases are excluded as ephemeral worker state. Import is
  transactional, idempotent, conflict detecting and tenant+subject scoped.
- Live PostgreSQL tests are registered in
  `security.test_postgres_market_timeframe_migration`.
- Runbook:
  `docs/operations/market-timeframe-sqlite-postgres-migration.md`.
- Runtime flag: `CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED`; it remains
  disabled pending latest CI and post-restart cycle validation.


## Legacy ecosystem preferences and notification history

`EcosystemStateSQLitePostgresMigrator` in
`core/ecosystem_state_sqlite_postgres_migration.py` explicitly binds only the
verified single-user legacy `preferences` and `notifications` keys to one
trusted tenant+subject. The runtime adapter
`TenantBoundEcosystemStateStore` delegates to
`TenantScopedEcosystemState`. The operator procedure is
`docs/operations/ecosystem-state-sqlite-postgres-migration.md`; live
PostgreSQL tests are registered in
`security.test_postgres_ecosystem_state_migration`. Runtime selection is
controlled by `CONTROLADOR_ECOSYSTEM_STATE_POSTGRES_ENABLED`, which requires
`CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED`. Both flags remain off by
default, and the legacy SQLite file is not auto-migrated.


## System-global notification outbox

The legacy queue is no longer an unaddressed migration gap. It has a dedicated
`NotificationOutboxSQLitePostgresMigrator` and
`PostgresPersistentNotificationOutbox` adapter. It remains system-global
because its source schema has no tenant/subject fields; the importer does not
infer recipient ownership. In-flight old-process leases are requeued while
preserving attempts and payloads. Runtime selection uses
`CONTROLADOR_SYSTEM_NOTIFICATION_OUTBOX_POSTGRES_ENABLED` and is mutually
exclusive with the tenant-scoped outbox flag. Live PostgreSQL tests cover
idempotency, lease fencing, delivery and conflict rollback.


## External infrastructure acceptance blockers

- AWS offsite PostgreSQL backup has a read-only preflight command:
  `python -m integration.aws_backup_preflight`. It checks STS workload
  identity, KMS key enabled/rotation and S3 Object Lock, versioning and
  default SSE-KMS. It deliberately never sets backup/restore or production
  durability claims. Live bucket/key/IAM and an actual decrypt + isolated
  restore remain deployment evidence.
- External worker deployment recipe:
  `docs/operations/postgres-backup-worker-deployment.md`. The one-shot worker
  exists, but no systemd timer or Windows scheduled task is installed by CI.
- OIDC live deployment acceptance:
  `docs/operations/oidc-live-deployment-acceptance.md`. Middleware and
  PostgreSQL membership/role code are tested; no real issuer/client/tenant
  directory has been provisioned and tested in the target environment.
