# Standalone runtime persistence migration inventory — 2026-11-29

## Purpose and safety rule

This inventory records the persistence boundaries constructed by `integration/standalone_runtime.py`. It is a migration plan, not a declaration that shared storage is enabled. SQLite remains the default and the single-replica topology guard must remain active until every required store, worker, backup path, and recovery path has a tested shared implementation.

No data is migrated by this document. No UI, Lovable project, EA, broker execution, or REAL-mode authorization is changed.

## Storage boundaries found in the runtime

| Runtime concern | Current store / file | Scope and migration notes |
|---|---|---|
| Fiscal reserve and pending queues | `fiscal-reserve.sqlite3` | Financial records; owner identity and backup coverage must be preserved. `TenantFiscalStoreFactory` is separate and does not mean the main reserve is tenant-migrated. |
| Legacy ecosystem state | `ecosystem-state.sqlite3` | Legacy single-runtime state; do not assign historical records to tenants without verified ownership. |
| Tenant preferences and notifications | `tenant-state.sqlite3` via `SQLiteTenantStorage` | Provider-neutral service boundary and runtime injection introduced in PRs #540/#541; PostgreSQL runtime adoption not enabled. |
| Provider connection registry | Same `tenant-state.sqlite3` | Requires the complete `TenantAtomicListStorage` contract; optional runtime injection introduced in PR #542. |
| Tenant decision memory | Same `tenant-state.sqlite3` | Requires atomic record-plus-index insertion; provider-neutral boundary/injection introduced in PR #543. |
| cTrader OAuth state | `tenant-ctrader-oauth-state.sqlite3` | Separate vault; state/nonce lifecycle and expiry must be preserved. |
| cTrader OAuth tokens | `tenant-ctrader-oauth-tokens.sqlite3` | Encrypted credential vault; requires production KMS/cipher integration and rotation/revocation tests. |
| MT5 relay tokens | `tenant-mt5-relay-tokens.sqlite3` | Secret/token vault; needs tenant isolation, encryption, rotation, and revocation semantics. |
| TradingView webhook secrets | `tenant-tradingview-webhook-secrets.sqlite3` | Secret vault; preserve constant-time verification and secret lifecycle. |
| TradingView alert inbox | `tenant-tradingview-alerts.sqlite3` | Tenant-owned event inbox; deduplication and replay protection must survive concurrent workers. |
| Signal evidence, outcomes, learning, snapshots | `tenant-signal-evidence.sqlite3` | Multiple stores share one file; migrate as one coordinated schema/transaction boundary or explicitly separate with consistency plan. |
| Notification outbox | `notification-outbox.sqlite3` | Separate from tenant notification inbox; requires durable leases, retry fencing, idempotency and worker supervision. |
| News evidence | `news-evidence.sqlite3` when configured | Must remain tenant/subject scoped; source provenance, deduplication, and retention need explicit policy. |
| Legacy decision memory | `decision-memory.sqlite3` | Legacy/global store; no automatic tenant attribution. |
| Market timeframe monitor | `market-timeframe-monitor.sqlite3` | Local worker state; shared lease/claim model needed before multi-replica operation. |
| Tenant connection timeframe monitor | `tenant-connection-timeframe-monitor.sqlite3` | Per-connection cycle state; needs distributed scheduling/leases and duplicate-notification protection. |
| Assistant conversations | `assistant-conversations.sqlite3` | Conversation ownership, retention, and deletion boundaries must be defined before shared migration. |
| Economic calendar | Injected store, validated against `economic-calendar.sqlite3` when file-backed | External worker/store lifecycle and freshness guarantees must be validated. |
| Fiscal tenant backup | `TenantFiscalStoreFactory` plus backup service | Verify every owner-sharded database is included in backup/restore and retention. |

## Migration sequence

1. Keep SQLite defaults and the single-replica guard.
2. Finish and validate the provider-neutral interfaces and runtime injection seams for tenant preferences/notifications, provider connections, and decision memory (PRs #540–#543).
3. Implement a production PostgreSQL adapter that satisfies every required atomic operation. Test concurrent duplicate append, indexed insert, unique upsert, updates, tenant/subject isolation, transaction rollback, and migration checksum drift against real PostgreSQL.
4. Migrate each credential vault independently, with encryption-at-rest, KMS-backed envelope encryption, key rotation, revocation, expiry, and audit tests. Never copy plaintext credentials into logs or migration reports.
5. Migrate evidence, outcomes, learning and market snapshots with a consistent ownership and transaction plan.
6. Migrate notification inbox/outbox and monitor state with durable leases, fencing tokens, idempotent delivery, bounded retries, dead-letter handling, and externally supervised workers.
7. Migrate assistant conversations, fiscal stores, calendar/news evidence, and legacy stores only after ownership, retention, backup, and restore rules are explicit.
8. Run a complete backup/restore drill and multi-instance failure tests. Only then reconsider the single-replica guard.

## Exit criteria before shared-storage production readiness

- Every runtime-created repository is inventoried and either migrated or explicitly proven local/single-instance by design.
- No direct SQLite constructor remains on a tenant-scoped production path unless explicitly covered by the topology guard and backup plan.
- PostgreSQL integration tests exercise the actual runtime composition, not only isolated adapters.
- Authentication middleware constructs trusted tenant contexts server-side; request-supplied tenant IDs are never trusted.
- KMS/object storage/worker adapters are real configured providers, not test doubles or interfaces only.
- Restore drills prove database, credential, notification, and evidence recovery.
- Readiness remains false and REAL execution remains disabled until independent release gates are satisfied.

## Related implementation work

- PR #540 — provider-neutral tenant ecosystem state boundary.
- PR #541 — runtime injection for tenant ecosystem state.
- PR #542 — runtime injection for atomic tenant provider-connection storage.
- PR #543 — runtime injection for tenant decision memory.

All listed PRs are incremental, draft work and must not be interpreted as merged or as production migration.
