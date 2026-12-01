# PostgreSQL execution intent and reconciliation ledger

## Purpose

`PostgresExecutionIntentLedger` is a tenant-scoped durable record of operation intent, idempotency identity, and final outcome. It is designed to complement the existing local execution ledger/lifecycle state machine when multi-instance production storage is introduced.

A unique constraint on `(tenant_id, idempotency_key)` prevents duplicate reservations within a tenant. Reusing the same key with a different payload hash or provider is rejected. State changes are locked and compare-and-set within a transaction, and each successful transition appends an audit event.

## State machine

- `RESERVED` may transition to `ACCEPTED`, `REJECTED`, or `UNKNOWN`.
- `UNKNOWN` may transition only through explicit reconciliation to `RECONCILED_EXECUTED` or `RECONCILED_NOT_EXECUTED`.
- `RECONCILED_EXECUTED` requires an external operation ID.
- Accepted, rejected, and reconciled states are terminal in this adapter.
- Repeating an idempotent transition to the already-current state returns the existing record.

The ledger does not execute, retry, or replay external operations. An uncertain timeout remains UNKNOWN until an authoritative provider query or operator reconciliation resolves it. It must never be blindly retried.

## Tenant and database controls

Every operation requires the canonical SaaS `TenantContext`. The migration enables and forces PostgreSQL RLS on both intent and audit-event tables. The service role should have SELECT/INSERT/UPDATE on intents and SELECT/INSERT on events, but no UPDATE/DELETE/TRUNCATE on the append-only event table. The database role must not be a superuser, owner, or `BYPASSRLS`.

## Validation boundary

Unit tests use fake DB-API connections. They verify tenant scoping, idempotency conflict detection, required SHA-256 payload identity, compare-and-set transitions, and explicit UNKNOWN reconciliation rules. They do not prove real PostgreSQL transaction isolation, concurrent reservation races, RLS, external broker idempotency, or reconciliation against a live provider.

This adapter is not wired into broker execution or the application runtime. DEMO/REAL operation gates remain unchanged; REAL stays disabled until separately authorized and reviewed.
