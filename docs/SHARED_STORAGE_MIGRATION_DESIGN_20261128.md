# Shared transactional storage migration — architecture and cutover design

Date: 28 November 2026  
Status: DESIGN BASELINE — NOT IMPLEMENTED, NOT PRODUCTION-READY

## Purpose and safety boundary

The standalone runtime is currently a single-host SQLite application. This design defines the complete migration boundary before any provider switch. Setting `CONTROLADOR_STORAGE_BACKEND=postgresql`, installing a driver, or adding one PostgreSQL repository is not a migration. The runtime must continue to reject unsupported backends and more than one replica until every required store, transaction, worker lease, identity boundary, and recovery path is migrated and tested.

The Lovable interface is not part of this work and must remain visually unchanged. SIMULAÇÃO/read-only provider behavior remains the only permitted operating mode. No order placement, REAL execution, or movement of money is enabled by this storage project.

## Runtime persistence inventory

The following surfaces are instantiated by `integration/standalone_runtime.py` or its composed services. The inventory is based on the runtime constructor, `standalone_foundation_status.py`, and the concrete store implementations.

| Domain | Current persistence / owner | Migration requirement |
|---|---|---|
| Fiscal reserve, domestic and foreign pending queues, review records | `fiscal-reserve.sqlite3`; `TenantFiscalStoreFactory` also creates owner-sharded local databases | One shared relational schema; preserve owner/tenant predicates, review history, uniqueness and atomic fiscal queue/review operations |
| Global ecosystem state | `ecosystem-state.sqlite3` | Decide which values are truly global vs tenant-owned; no accidental cross-tenant shared mutable state |
| Tenant state and provider connection registry | `tenant-state.sqlite3` through `SQLiteTenantStorage` | Shared SQL implementation of the existing tenant storage contract; every query scoped by tenant and subject |
| cTrader OAuth state | `tenant-ctrader-oauth-state.sqlite3` | Atomic one-time consume, expiry, replay prevention and tenant/connection binding |
| cTrader OAuth tokens | `tenant-ctrader-oauth-tokens.sqlite3` | Persist ciphertext/key ID only; KMS envelope encryption and key-version recovery; tenant/connection-bound AAD |
| MT5 relay tokens | `tenant-mt5-relay-tokens.sqlite3` | Shared hashed-token registry, revocation and atomic token validation |
| MT5 relay runtime files | `tenant-mt5-relays/` | Replace local filesystem ownership/state with durable shared object storage or prove immutable artifacts are safely replicated; no shared writable local-volume assumption |
| TradingView webhook secrets and alert inbox | `tenant-tradingview-webhook-secrets.sqlite3`, `tenant-tradingview-alerts.sqlite3` | Shared secret-hash lookup, idempotent event ingestion and transactional alert + notification publication |
| Tenant market-data monitor | `tenant-connection-timeframe-monitor.sqlite3` | Watches, accepted candle results, processing leases and event outbox in shared SQL; all writes fenced by tenant/account/symbol/timeframe and lease token |
| Legacy/global timeframe monitor | `market-timeframe-monitor.sqlite3` | Explicitly classify/deprecate or migrate; do not silently merge legacy rows into tenant state |
| Signal evidence, snapshots, operation learning, strategy trials/outcomes | `tenant-signal-evidence.sqlite3` | Preserve append-only evidence, immutable snapshots, hashes/triggers, outcome provenance and atomic evidence/outcome relations |
| Forecast audit | `tenant-forecast-audit.sqlite3` when configured | Include only after registry, outcome provenance and temporal holdout contracts are defined; no caller-asserted OOS proof |
| Security audit | `security-audit.sqlite3` when provisioned | Determine whether the current audit writer is instantiated in runtime; migrate append-only event schema, retention, correlation IDs and failure semantics before enabling protected production writes |
| Decision memory | `decision-memory.sqlite3` | Tenant-scoped immutable/auditable records and provenance |
| Assistant conversations | `assistant-conversations.sqlite3` | Tenant + authenticated subject ownership; enforce conversation ownership on every message read/write |
| Generic notification outbox | `notification-outbox.sqlite3` | Shared SQL transactional outbox with stable event IDs, retries, dead-lettering, idempotency and fencing |
| Tenant notification inbox/outbox | Uses `SQLiteTenantStorage` plus tenant outbox tables | Inbox append + outbox insert remain one transaction; preserve recipient tenant/subject and at-least-once delivery contract |
| Economic calendar and news evidence | `economic-calendar.sqlite3` and `news-evidence.sqlite3` when configured/injected | Migrate observation/evidence schemas, source provenance, freshness metadata, deduplication keys and append-only rules; preserve configured-source coverage and event lineage |
| Backup metadata and local backups | SQLite backup service/scheduler and tenant fiscal backup service | Replace local-only assumptions with managed snapshots/PITR and off-host encrypted backup; validate full restore, not just database integrity |

The foundation readiness inventory also recognizes optional `tenant-forecast-audit.sqlite3` and `security-audit.sqlite3` files. Their presence/readiness is distinct from proof that the corresponding writer is wired into the live runtime; the exact audit-writer composition must be verified before cutover. The current PostgreSQL encrypted push-subscription store is a narrow adapter for one table. It does not satisfy the storage contract for any other domain and must not be treated as the shared database implementation.

## Cross-cutting invariants

1. **Identity precedes data access.** A trusted OIDC/session boundary must authenticate the subject, verify issuer/audience/signature/expiry/revocation, and construct a canonical tenant context. Existing `TenantContext` shape validation is not authentication. The current standalone runtime requires static `CONTROLADOR_SINGLE_USER_IDENTITY` and constructs `TenantContext(tenant_id="local-single-user", subject_id=configured_identity)`; this is a single configured local identity, not multi-tenant session authentication. `saas/identity.py` consumes an already trusted provider, and `security/wsgi_identity.py` only consumes server-injected claims; neither module authenticates credentials or manages sessions.
2. **Tenant isolation is mandatory at every repository boundary.** Every primary key, unique key, foreign key, select, update, delete, lease, audit row and outbox record must carry tenant ownership where applicable. Use database row-level security as defense in depth, not as a replacement for application predicates.
3. **One transaction owns each business invariant.** Do not split writes that must succeed together across independent databases. Examples: accepted candle result + learning/evidence reference + notification outbox; TradingView event + alert inbox + notification outbox; fiscal queue transition + review audit; OAuth state consumption + connection transition where applicable.
4. **Leases require fencing.** Use an atomic database claim, a unique random owner token, bounded expiry, renewal only by the current unexpired token, and conditional result/outbox commit that checks the same token. A worker that lost its lease must be unable to commit.
5. **Outbox delivery is at-least-once.** Claim rows atomically (PostgreSQL `FOR UPDATE SKIP LOCKED` or equivalent), retain stable event IDs, retry with bounded backoff, dead-letter terminal failures, and require provider-side idempotency/deduplication. Never claim exactly-once external delivery.
6. **Secrets remain outside the database in plaintext.** OAuth tokens are encrypted with KMS/envelope encryption; database rows contain ciphertext, key ID/version and required metadata only. Hash relay/webhook bearer secrets. Rotation and old-key recovery must be tested.
7. **Append-only evidence remains immutable.** Preserve hashes, provenance, timestamps and database constraints/triggers. Corrections are new records with explicit supersession links, not silent updates.
8. **No silent fallback.** If PostgreSQL, KMS, identity, migration version, or shared lease backend is unavailable, production readiness and protected writes fail closed. Never fall back to a local SQLite file.
9. **Backups cover the entire consistency boundary.** Snapshot/PITR policy must include every migrated table and object store, with encryption, retention, off-host copies and restore drills. A successful database ping or integrity check is not a recovery test.


## Tenant key/value repository contract and atomic capabilities

The current `TenantStorageBoundary` defines only `get`, `put` and `delete`. The active `SQLiteTenantStorage` also exposes five additional atomic read-modify-write operations used by higher-level tenant state workflows:

- `append_unique_list_item`
- `put_if_absent_with_index`
- `upsert_unique_list_item`
- `update_list_item`
- `update_list_item_unique`

These operations protect deduplication, record/index consistency, stable connection IDs and tenant-local uniqueness. They must not be emulated by a production adapter as separate `get` then `put` calls. The contract now declares a separate runtime-checkable `TenantAtomicListStorage` protocol, and tests assert that SQLite implements it while a basic get/put/delete-only probe does not. Any future shared adapter must satisfy both contracts before runtime composition can select it. This protocol formalizes the capability boundary; it does not implement PostgreSQL or authorize a backend switch.

## Target architecture

- One managed PostgreSQL cluster (or equivalent shared transactional database) with TLS, connection pooling, least-privilege runtime and migration identities, versioned schema migrations, PITR and tenant-aware audit.
- Provider-neutral repository interfaces grouped by bounded context, not one generic key/value abstraction forced onto relational workflows.
- A single transaction manager/unit-of-work for related domain writes.
- Dedicated distributed lease coordination backed by PostgreSQL atomic transactions unless a separately operated coordination service is justified.
- External KMS/secrets manager for encryption keys and provider credentials.
- Trusted OIDC identity middleware; runtime receives only verified claims and builds tenant context server-side.
- Shared durable object storage for relay artifacts and backup archives where required.
- Centralized rate limiting, audit/logging and metrics outside application-process memory.

## Migration sequence and gates

### Stage 0 — Inventory and contract freeze
- Complete exact schema inventory for every instantiated store, including economic calendar, news, relay files and optional modules.
- Record every transaction boundary, uniqueness rule, foreign key, trigger, retention rule and data classification.
- Freeze repository contracts and document all callers.
- Exit: no unknown runtime SQLite path remains; every database has owner, backup coverage and migration mapping.

### Stage 1 — Identity and shared database foundation
- Provision non-production PostgreSQL, TLS, roles, connection pool and KMS test keys.
- Implement trusted identity middleware and negative tests for forged/missing/expired/revoked claims.
- Add versioned, repeatable schema migrations and startup compatibility checks.
- Implement shared tenant storage and prove isolation under adversarial cross-tenant tests.
- Exit: no production writes until identity and storage both report READY; SQLite topology guard remains active.

### Stage 2 — Domain repositories and atomic workflows
- Migrate tenant/provider metadata, OAuth state/tokens, relay/webhook secrets, fiscal records, assistant conversations, decisions, snapshots, signal/outcome/learning and calendar/news evidence.
- Migrate monitor watches/results/leases and both notification outboxes as one transactional design.
- Keep existing SQLite as source during a controlled export; verify row counts, checksums, ownership, foreign keys, uniqueness and immutable hashes before cutover.
- Exit: dual-read comparison and deterministic reconciliation pass; no split-brain writes; no lost or duplicated business events.

### Stage 3 — Workers and multi-replica correctness
- Run two or more independent application/worker processes against the same shared database.
- Prove lease fencing, crash recovery, outbox claiming, idempotent retry, OAuth refresh serialization and tenant isolation.
- Prove graceful shutdown and database failover behavior.
- Exit: concurrency suite passes repeatedly under forced process termination and network/database faults.

### Stage 4 — Backup, restore and operational hardening
- Configure encrypted off-host backups, PITR, retention, monitoring, alerting, restore automation and documented RPO/RTO.
- Restore into a clean isolated environment and validate application-level invariants, not only SQL integrity.
- Exercise KMS key rotation and recovery from an older key version.
- Exit: signed-off recovery drill with measured RPO/RTO and no missing domain state.

### Stage 5 — Controlled cutover
- Run a maintenance-window migration with writes paused or a rigorously proven CDC/dual-write protocol.
- Take final snapshot, migrate delta, verify all checksums and tenant counts, then switch the runtime backend.
- Keep SQLite guard and single-replica limit until post-cutover smoke, concurrency and restore checks pass.
- Rollback only through a tested reverse/restore plan; never run independent writable SQLite and PostgreSQL copies.
- Exit: production environment evidence and owner approval. This stage does not authorize REAL trading.

## Required automated acceptance suite

- Cross-tenant read/update/delete and identifier-guessing tests for every repository.
- Transaction rollback tests for every multi-record business invariant.
- Two-worker duplicate-candle and duplicate-outbox-claim tests.
- Stale lease owner cannot commit result, outcome or notification.
- Crashed lease owner is recoverable after expiry.
- OAuth state is one-time across replicas; OAuth token refresh rotation is serialized.
- KMS unavailable/rotated/old key cases fail closed and preserve recoverability.
- Database unavailable, failover, connection pool exhaustion and migration-version mismatch fail closed.
- Export/import checksums and counts reconcile for every source SQLite database.
- Full restore validates fiscal queues, connection metadata, signal history, alerts, pending notifications and assistant ownership.
- Production readiness cannot report READY if any required store or provider is missing.
- All provider adapters remain read-only; no order or money-movement route becomes reachable.

## Current verified state

- CI at commit `d937a9a3631f43f110cd9c157794d3b576b6c1b2` passed all jobs, including the complete test suite.
- Runtime remains wired to SQLite and single-host/single-runtime.
- `integration/deployment_topology_guard.py` correctly rejects non-SQLite backend declarations and more than one expected replica.
- `security/tenant_storage.py` is a provider-neutral key/value contract; `security/sqlite_tenant_storage.py` is the active local implementation.
- The current runtime uses a static single-user environment identity and local tenant context. The external trusted identity provider/session verifier is not implemented in these runtime modules.
- `security/postgres_encrypted_push_subscription_store.py` is limited to encrypted push subscriptions.
- `requirements.txt` does not yet include a PostgreSQL driver.
- Trusted external authentication, shared general-purpose persistence, distributed leases, shared outbox, KMS production provisioning and full recovery validation are not proven.

**Conclusion:** the foundation is not yet SaaS-production-ready or multi-replica-ready. This design is a migration prerequisite, not evidence that migration has occurred.
