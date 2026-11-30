# Foundation persistence and activation inventory

Updated: 2026-11-30

This document separates code that exists from services that are actually active. An adapter, schema migration, or constructor injection point does not prove that production data is stored there.

## Shared PostgreSQL paths implemented as opt-in adapters

| Boundary | PostgreSQL implementation | Runtime path | Readiness |
|---|---|---|---|
| Tenant ecosystem state | `PostgresTenantStorage` | Optional injection | Requires independently verified readiness evidence |
| Provider connections | Shared tenant storage atomic-list operations | Optional injection | Fail-closed unless readiness evidence is supplied |
| Decision memory | Shared tenant storage indexed operations | Optional injection | Fail-closed unless readiness evidence is supplied |
| OAuth state and encrypted OAuth tokens | Dedicated PostgreSQL adapters | Optional injection | Provider/KMS readiness still unproven |
| MT5 Relay token hashes | Dedicated PostgreSQL adapter | Optional injection | Fail-closed pending readiness evidence |
| TradingView webhook secret hashes | Dedicated PostgreSQL adapter | Optional injection | Fail-closed pending readiness evidence |
| TradingView alert inbox | Dedicated PostgreSQL adapter | Optional injection | Fail-closed pending readiness evidence |
| Signal evidence and directional outcomes | PostgreSQL migration v8 + adapter | Optional injection in `StandaloneRuntime` | Fail-closed pending readiness evidence |
| Account timeframe monitor | PostgreSQL migration v9 + SQL compatibility adapter | Optional injection in `StandaloneRuntime` | Fail-closed pending readiness evidence |
| Tenant notification outbox | PostgreSQL outbox + dispatcher/worker injection | Optional injection in `StandaloneRuntime` | Fail-closed pending readiness evidence |

The signal-evidence, timeframe-monitor and tenant-notification adapters are opt-in. SQLite remains the default. Their PostgreSQL schemas are exercised by live integration tests, but no production database connection is configured by these code changes.

## Still using local SQLite in the current runtime

These paths must be migrated or explicitly approved as local-only before the shared-storage foundation can be called complete:

- Fiscal reserve entries, settings, domestic/foreign pending queues and review records.
- Assistant conversations and message history.
- Generic notification outbox used by non-tenant notifications.
- Tenant operation-learning hash chain.
- Strategy robustness/trial ledger.
- Tenant market snapshots and snapshot hash evidence.
- Legacy market timeframe monitor.
- News evidence and news correlation persistence.
- Economic-calendar observations/cache.
- Probability forecast audit.
- Security audit log.
- Any other store still constructed directly from a local database path in `StandaloneRuntime`.

The signal-evidence database file contains multiple logical stores. Foundation status reports signal evidence/outcomes, operation learning, strategy robustness and market snapshots separately so injecting the signal-evidence adapter cannot hide sibling SQLite dependencies.

## Services not configured or not independently proven

- No production PostgreSQL endpoint, credentials, connection pool, failover or monitoring is supplied by these PRs.
- No production KMS, key rotation, object-store backup provider, retention lock, scheduled backup, point-in-time recovery or restore drill is proven.
- OIDC verification code exists as a separate opt-in identity boundary, but it is not wired into the standalone runtime request lifecycle; local single-user identity remains active.
- A PostgreSQL notification outbox persists and coordinates work, but closed-app delivery still depends on a configured and tested external tenant-aware sink (for example, a real push provider).
- A TradingView webhook is an alert event, not a continuous live market-data feed. Real-time market data still depends on an active provider session/relay and its freshness checks.
- The runtime single-instance/SQLite topology guard remains in place. Do not enable multiple replicas until all stores, workers, auth, backup and recovery paths use verified shared services.

## Completion rule

A boundary is not complete merely because its adapter or migration exists. It needs runtime adoption, tenant-isolation and concurrency tests, health/readiness evidence, backup and restore coverage, and a verified operational provider. The application remains in SIMULAÇÃO; REAL execution stays disabled.
