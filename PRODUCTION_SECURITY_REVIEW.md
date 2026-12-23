# Production security and execution review

Review target: `fix/hospedagem-persistencia-segura-20261223`.
Read-only code review only. No broker was initialized and no execution, reconciliation, or close method was called.

## Findings requiring closure before any public deployment

### 1. Trusted identity header is not token verification

In `app.py`, `_authorize_remote_mutation` reads the configured `CONTROLADOR_TRUSTED_IDENTITY_HEADER` and accepts any non-empty header value when remote access is required. This function does not validate a JWT signature, issuer, audience, expiry, subject, or tenant claim.

A reverse proxy can be a trusted identity boundary only if it strips client-supplied copies and injects a cryptographically verified identity after authentication. The current application code does not establish or verify those guarantees. Do not expose write endpoints publicly until this trust boundary is implemented and tested.

### 2. REAL execution is gated, but routes and mutation methods exist

`app.py` exposes REAL runtime status, prepare, and confirm routes. `RealRuntimeController` requires explicit environment authorization, safety readiness, admission, and a short-lived human confirmation before dispatch. Those gates are meaningful defense-in-depth, but deployment must still ensure the corresponding environment variables remain unset/false and that the broker adapter cannot become available unintentionally.

The controller also contains `close_and_reconcile`, which calls a broker adapter's `close_position`. This is a real mutation capability. It was not invoked during this review. Production validation must test that all REAL mutation routes and methods are unreachable/denied while REAL is disabled, including close and reconciliation flows.

### 3. DecisionStore silently degrades to memory

`analysis/decision_store.py` catches SQLite initialization and write errors. Initialization failure sets `database_path=None`; later save/load operations then behave as in-memory/no-persistence. This is acceptable for some local/test scenarios but is not acceptable as a production persistence guarantee. Production mode must fail closed and report unhealthy storage rather than silently accept writes that will be lost on restart.

### 4. Multiple persistence boundaries are still local

Operational memory, safety state, execution ledger, lifecycle, checkpoints, automation lifecycle, ecosystem preferences and notifications use JSON/SQLite local stores. The independent Supabase project has not been connected to these stores. A container restart or replacement can lose state unless a durable volume or remote database adapter is deliberately configured. A persistent disk alone does not solve multi-instance consistency or tenant isolation.

### 5. Tenant identity is not established by a header alone

The tenant-aware production storage interface is currently a contract/policy, not a verified Supabase adapter. The request boundary must derive subject and tenant from verified identity claims; it must not trust a tenant ID supplied by the browser. PostgreSQL RLS must independently enforce access using a least-privilege runtime role.

## Required security acceptance tests

- Missing, malformed, expired, wrong-issuer, wrong-audience, and wrong-signature tokens are rejected.
- A valid user cannot read or write another tenant's records, even by changing request payloads.
- A forged identity header supplied directly by a client is ignored/rejected.
- REAL prepare, confirm, close, and reconcile paths are denied when REAL is disabled, even if the UI is modified.
- No MT5 initialization, broker dispatch, or external position mutation occurs during startup, health checks, tests, migration, or recovery.
- Storage initialization/write failure makes production health unhealthy and rejects mutations; no memory/SQLite/JSON fallback is silently accepted.
- Restart and multi-instance tests prove ledger idempotency, recovery, and consistent state.

## Current disposition

**Not production-ready.** Keep this branch as a preparation branch. Do not configure a public Render service, connect live broker credentials, enable REAL environment variables, or migrate user data until the blockers above are implemented, reviewed, and tested.
