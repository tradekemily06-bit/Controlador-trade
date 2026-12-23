# Remote persistence map

Review target: branch `fix/hospedagem-persistencia-segura-20261223`.
This document is an inventory, not a migration or a claim that production persistence is ready.

## Current durable local stores

| Data | Current implementation | Current location | Remote migration requirement |
|---|---|---|---|
| Operational memory and preferences/state | `PersistentOperationalRecorder` / operation memory store | `operation-memory.json` | Tenant-scoped records with atomic updates and versioning |
| Operational safety / kill-switch state | `OperationalSafetyStore` | `operational-safety.json` | Strongly consistent safety state; fail closed if unavailable |
| Execution ledger | `ExecutionLedger` | `execution-ledger.json` | Transactional unique request IDs, immutable transitions, reconciliation |
| Execution lifecycle | `ExecutionLifecycleStore` | `execution-lifecycle.json` | Transactional lifecycle history and tenant isolation |
| Recovery checkpoint | `RuntimeCheckpointStore` | `runtime-checkpoint.json` | Durable versioned checkpoints and atomic recovery |
| Automation lifecycle | `AutomationLifecycleStore` | `automation-lifecycle.json` | Tenant-scoped durable lifecycle records |
| Decision memory | `DecisionStore` | SQLite `decision-memory.sqlite` | Exact numeric representation, tenant-scoped queries, transactional writes |
| HTTP security audit | `security_audit.py` | In-memory by default; optional SQLite via `CONTROLADOR_SECURITY_AUDIT_DB` | Centralized append-only audit trail, retention and privacy policy |

## Data currently held only in process memory

`EcosystemService` currently initializes these collections in memory:
- learning sources;
- learning resources;
- learning observations;
- learning activities;
- learning attempts.

These collections are not restored by the durable stores listed above. A process restart can therefore lose them. Before moving them to a database, define ownership, tenant boundaries, retention, and which states are authoritative.

Other state such as current market-data runtime integrity and health observations is runtime state, not a historical data store. It needs an explicit decision on whether to persist, reconstruct from source, or intentionally reset on restart.

## Identity and authorization gaps to close before multi-user production

- The HTTP trusted identity integration currently reads a configured header. That is not, by itself, proof of verified JWT/OIDC claims or a trusted tenant mapping.
- The production storage boundary exposes tenant-aware interfaces, but the default implementation is not evidence of a connected Supabase/PostgreSQL adapter.
- Do not trust a client-supplied tenant ID. Resolve subject and tenant from a verified identity token and enforce authorization in the database (RLS) and service layer.
- Use a least-privilege database role. The web runtime must not use a service-role key for user-facing requests.

## Execution safety observations

- The application exposes REAL runtime status, prepare, and confirm routes in `app.py`.
- The existence of these routes is not proof that a REAL order can succeed; it is also not proof that REAL execution is globally impossible.
- Any hosted deployment must keep REAL disabled by configuration and enforce the restriction in the server-side execution boundary, independently of UI labels.
- Migration work must not invoke broker adapters, initialize MT5, send orders, reconcile external positions by mutation, or alter existing DEMO positions.

## Migration order proposed (not yet implemented)

1. Define canonical data ownership, tenant identity, and retention for each record type.
2. Design PostgreSQL schema with exact numeric types, uniqueness, foreign keys, append-only audit where appropriate, and RLS.
3. Implement a storage interface and PostgreSQL adapter behind explicit configuration; production must fail closed instead of silently falling back to SQLite or JSON.
4. Add import/export tooling with checksums, dry-run, duplicate detection, and idempotent retries. Do not run it against any live data until separately approved.
5. Test transaction boundaries, concurrency, restart recovery, tenant isolation, backup/restore, and multi-device read-after-write.
6. Only after all tests pass, configure a Render service and secrets. Keep production deployment separate from this branch and require explicit approval.

## Current infrastructure evidence

At the time of this review, the independent Supabase project was healthy but had no public tables or migrations. The Render workspace had no web services and no managed PostgreSQL instances. No database objects, credentials, services, or deployments were created by this review.
