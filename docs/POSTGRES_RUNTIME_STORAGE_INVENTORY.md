# Standalone runtime persistence inventory

This inventory is based on the current `integration/standalone_runtime.py` composition. It describes the backend actually selected by the runtime, not merely adapters or PostgreSQL tables that exist elsewhere.

## Current composition

| Domain / component | Runtime construction | Current default | Injection point | Status |
|---|---|---|---|---|
| Fiscal reserve + domestic/foreign pending queues | `migrate_fiscal_schema`, `FiscalReserve`, `FiscalPendingQueue`, `FiscalDomesticPendingQueue` | Shared local SQLite file `fiscal-reserve.sqlite3` | `tenant_fiscal_storage` is passed to `TenantFiscalStoreFactory`, but the primary single-user fiscal repositories are still constructed directly on SQLite | Partial; do not claim complete fiscal PG runtime |
| Ecosystem preferences and notifications | `EcosystemStateStore` | `ecosystem-state.sqlite3` | No constructor injection in current runtime | SQLite-only |
| Tenant state | `SQLiteTenantStorage` -> `TenantScopedEcosystemState` | `tenant-state.sqlite3` | `tenant_state_storage` | Injectable |
| Timeframe cycle state | `TenantTimeframeCycleStore` | Reuses tenant storage unless separate adapter supplied | `tenant_timeframe_cycle_storage` | Injectable; separate adapter contract not verified by runtime tests |
| Provider connections | `TenantProviderConnectionRegistry` | Reuses tenant storage | `tenant_provider_connection_storage` | Injectable; requires atomic list contract |
| cTrader OAuth state/tokens | `TenantOAuthStateVault`, `TenantOAuthTokenVault` | Separate SQLite files | `tenant_oauth_state_storage`, `tenant_oauth_token_storage` | Injectable |
| MT5 relay tokens | `TenantMT5RelayTokenVault` | Local SQLite by default | `tenant_mt5_relay_token_storage` | Injectable |
| TradingView webhook secrets and alerts | `TenantTradingViewWebhookVault`, `TenantTradingViewAlertInbox` | Separate SQLite files | `tenant_tradingview_webhook_storage`, `tenant_tradingview_alert_storage` | Injectable |
| Signal evidence and outcomes | `TenantSignalEvidenceStore`, `TenantSignalOutcomeStore` | `tenant-signal-evidence.sqlite3` | `tenant_signal_evidence_storage` | Injectable; evidence/outcome must share one atomic storage boundary |
| Strategy trials | `TenantStrategyTrialLedger` | Shares signal-evidence SQLite file | `tenant_strategy_trial_storage` | Injectable |
| Operation learning | `TenantOperationLearningStore` | Shares signal-evidence SQLite file | `tenant_operation_learning_storage` | Injectable |
| Market snapshots | `TenantMarketSnapshotStore` | Shares signal-evidence SQLite file | `tenant_market_snapshot_storage` | Injectable |
| Tenant fiscal repositories | `TenantFiscalStoreFactory` | Per-owner sharded SQLite when no adapter is supplied | `tenant_fiscal_storage` | Shared storage path exists; runtime's primary fiscal path remains SQLite |
| Tenant notification outbox | Tenant notification dispatcher/worker | SQLite-backed by default | `tenant_notification_outbox` | Injectable |
| General notification outbox | `PersistentNotificationOutbox` | `notification-outbox.sqlite3` | No constructor injection in current runtime | SQLite-only |
| Decision memory | `TenantScopedDecisionMemory` via `EcosystemService` | `tenant-state.sqlite3` by default; tenant/subject-scoped indexed records | `tenant_decision_memory_storage` is passed to the runtime-owned decision memory | Tenant-scoped service path wired; atomic record+index insert required; legacy global SQLite history remains separate and is not auto-imported |
| Learning area state | `LearningStateStore(TenantEcosystemLearningStateStore)` | `tenant-state.sqlite3` through `SQLiteTenantStorage` by default; tenant/subject-scoped JSON key | Uses `tenant_state_storage` when injected | Tenant-scoped backend wired; domain schema validation remains in `LearningStateStore`; legacy global learning records are intentionally not auto-imported |
| News evidence | News evidence correlator/store | `news-evidence.sqlite3` by default | `news_evidence_storage` | Injectable |
| Economic calendar | `SQLiteEconomicCalendarStore` in environment factory | SQLite contract, optionally wraps shared storage | `economic_calendar_store` | Partial; environment factory currently routes through generic timeframe compatibility storage |
| Generic market timeframe monitor | `MarketTimeframeMonitor` | `market-timeframe-monitor.sqlite3` | `market_timeframe_storage` | Injectable |
| Per-connection timeframe monitor | `TenantConnectionTimeframeMonitor` | `tenant-connection-timeframe-monitor.sqlite3` | `tenant_connection_timeframe_storage` | Injectable |
| Assistant conversations | `AssistantConversationStore` | `assistant-conversations.sqlite3` | `assistant_conversation_storage` | Injectable |

## Composition blockers to resolve before enabling PostgreSQL

1. The environment factory currently constructs one `PostgresTenantConnectionTimeframeStorage` and assigns it to several unrelated flags (fiscal, snapshots, strategy trials, operation learning, account timeframe, generic timeframe). The adapters may share a connection pool/schema, but each repository contract must be verified independently; a common connection wrapper is not proof that each domain adapter is compatible.
2. The primary fiscal reserve/queues are constructed directly against `fiscal-reserve.sqlite3` before the tenant fiscal factory is created. The shared tenant fiscal injection therefore does not by itself migrate the primary fiscal UI/API path.
3. `EcosystemStateStore` and `PersistentNotificationOutbox` are still constructed directly with SQLite paths. They still need independent storage contracts and runtime injection.
4. Decision memory now uses `TenantScopedDecisionMemory` through `EcosystemService` with the runtime's trusted local tenant context. The adapter must provide atomic indexed insertion; this wiring alone does not prove PostgreSQL production durability. Legacy `DecisionStore` history remains separate and is not migrated or assigned to the local tenant.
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
- This document does not certify production readiness or backup/restore.
