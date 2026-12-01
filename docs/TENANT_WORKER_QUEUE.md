# Tenant-scoped PostgreSQL worker queue

## Contract

`PostgresTenantJobQueue` is an optional durable queue for background work. Every operation requires the canonical `saas.contracts.TenantContext` returned by the SaaS identity boundary. The caller must construct that context only after authentication and tenant membership/authorization checks.

Jobs are deduplicated by `(tenant_id, idempotency_key)`. Reusing a key with a different job type or payload is rejected. Claiming uses PostgreSQL row locks with `SKIP LOCKED`; a claim increments a monotonic fencing token and installs a time-limited lease. Heartbeat, completion, and failure updates require the same tenant, worker ID, fencing token, running state, and unexpired lease. A stale worker therefore cannot commit queue state after a newer claim has taken ownership.

## Worker runner

`WorkerRunner` processes one job at a time and can be run as an independent service process. Multiple replicas can share the queue; PostgreSQL claim locks coordinate them. The runner obtains tenant contexts from a trusted service-side provider, routes jobs to registered handlers, renews leases in a heartbeat thread, and requests graceful shutdown through `stop()`. A handler receives a lease-lost event and must stop before starting additional external side effects when ownership is lost. Heartbeat outages fail closed.

## Delivery and side effects

Delivery is **at least once**, not exactly once. A worker can perform an external side effect and crash before recording completion. Job handlers must therefore be idempotent. External systems must receive a stable idempotency key where supported; otherwise the workflow needs a durable intent/result ledger and reconciliation before retrying uncertain outcomes. Fencing protects queue state; it cannot fence a broker, payment provider, or arbitrary external API unless that system also validates the token.

## Deployment

Apply `storage/migrations/0002_tenant_worker_jobs.sql` with a dedicated migration role. Grant only required SELECT/INSERT/UPDATE permissions to the worker role. The role must not be a superuser, table owner, or `BYPASSRLS`. Keep PostgreSQL credentials in a secret manager. Each worker operation sets transaction-local `app.tenant_id`; the tenant context must come from a trusted identity/service boundary.

The worker pool must process one tenant context at a time. Do not give a worker an arbitrary tenant ID from an untrusted queue message. Apply bounded concurrency and per-tenant fairness in the dispatcher before increasing worker count.

## Validation boundary

Unit tests use fake queue/DB-API objects. They validate runner lifecycle, tenant context requirements, SQL shape, idempotency conflict behavior, lease token propagation, stale completion rejection, and input validation. They do not prove actual PostgreSQL locking, concurrent worker races, RLS, failover, clock behavior, or external side-effect idempotency.

Before production use, add real PostgreSQL integration tests for two concurrent claimers, lease expiry/reclaim, fencing-token monotonicity, stale heartbeat/complete/fail rejection, duplicate enqueue races, transaction rollback, tenant RLS isolation, database restart, and worker process termination. Until then this is an implementation candidate, not a production-enabled worker service.
