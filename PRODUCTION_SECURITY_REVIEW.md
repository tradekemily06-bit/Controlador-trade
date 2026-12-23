# Production security and execution review

Review target: `fix/hospedagem-persistencia-segura-20261223`.
Read-only code review only. No broker was initialized and no execution, reconciliation, or close method was called.

## Findings requiring closure before any public deployment

### 1. Trusted identity header is not token verification

In `app.py`, `_authorize_remote_mutation` reads the configured `CONTROLADOR_TRUSTED_IDENTITY_HEADER` and accepts any non-empty header value when remote access is required. This function does not validate a JWT signature, issuer, audience, expiry, subject, or tenant claim.

A reverse proxy can be a trusted identity boundary only if it strips client-supplied copies and injects a cryptographically verified identity after authentication. The current application code does not establish or verify those guarantees. Do not expose write endpoints publicly until this trust boundary is implemented and tested.

### 2. REAL close route does not visibly repeat the safety/admission gate

`app.py` exposes REAL status, prepare, confirm, reconcile, and close routes. The prepare path checks authorization, safety readiness, and admission; the confirm path passes those current reports into `RealManualConfirmationGate`, which rechecks the gateway contract before dispatch. However, `RealRuntimeController.close_and_reconcile` previously called the registered adapter's `close_position` after checking only that the request and external IDs matched the ledger. It did not call `_dependencies()` or require a fresh human confirmation. The `/api/runtime/real/close` route calls this method. **A fail-closed guard has now been added on this branch:** the method raises `PermissionError` and does not access the ledger or broker adapter. The route therefore cannot close a REAL position through this controller. This is a temporary safety block, not a completed close workflow; a dedicated authorization/admission and human-confirmation flow plus tests are still required.

There are also separate `/api/runtime/close` and `/api/runtime/reconcile` routes delegated to the ecosystem service. They may act on the MT5 integration and are distinct from the REAL controller routes. They were not invoked. Do not use these endpoints for health checks or validation, and do not test them against the user's 26 external DEMO positions.

**Additional route found during follow-up review:** `POST /api/runtime/cycle` calls `SERVICE.run_mt5_cycle(...)` whenever the selected mode and leverage checks do not trigger the blocked-analysis branch. The service call can enter the configured execution-provider path; its actual behavior depends on runtime configuration. This route was not invoked, and no claim is made that it sent an order. Before any remote exposure, inspect and test this entire path with a strictly isolated fake/paper adapter, and prove that the production configuration cannot dispatch orders unexpectedly. Do not use this route as a health check or run it against the user's external DEMO positions.

The controller's REAL adapter and its mutation methods were not invoked during this review. Production validation must prove that every REAL and MT5 mutation route is denied when execution is disabled, including cycle, close, and reconciliation flows.

### 3. DecisionStore silently degrades to memory

`analysis/decision_store.py` catches SQLite initialization and write errors. Initialization failure sets `database_path=None`; later save/load operations then behave as in-memory/no-persistence. This is acceptable for some local/test scenarios but is not acceptable as a production persistence guarantee. Production mode must fail closed and report unhealthy storage rather than silently accept writes that will be lost on restart.

### 4. Multiple persistence boundaries are still local

Operational memory, safety state, execution ledger, lifecycle, checkpoints, automation lifecycle, ecosystem preferences and notifications use JSON/SQLite local stores. The independent Supabase project has not been connected to these stores. A container restart or replacement can lose state unless a durable volume or remote database adapter is deliberately configured. A persistent disk alone does not solve multi-instance consistency or tenant isolation.

### 5. Tenant identity is not established by a header alone

The tenant-aware production storage interface is currently a contract/policy, not a verified Supabase adapter. The request boundary must derive subject and tenant from verified identity claims; it must not trust a tenant ID supplied by the browser. PostgreSQL RLS must independently enforce access using a least-privilege runtime role.

## Regression test added on the preparation branch

`tests/test_real_close_fails_closed.py` asserts that `close_and_reconcile` raises `PermissionError` before touching runtime state or any broker registry/adapter. The test constructs the controller without dependencies, so it cannot initialize or call a broker. The test is committed but has **not yet been executed by CI**; no workflow run is claimed.

## Required security acceptance tests

- Missing, malformed, expired, wrong-issuer, wrong-audience, and wrong-signature tokens are rejected.
- A valid user cannot read or write another tenant's records, even by changing request payloads.
- A forged identity header supplied directly by a client is ignored/rejected.
- REAL prepare, confirm, close, and reconcile paths are denied when REAL is disabled, even if the UI is modified. The REAL close method now fails closed in this branch; automated tests must prove that it never accesses the broker adapter.
- `/api/runtime/cycle`, `/api/runtime/close`, `/api/runtime/reconcile`, and their REAL counterparts are never invoked against a live or external DEMO account during validation; use isolated fakes and prove no dispatch when execution is disabled.
- No MT5 initialization, broker dispatch, or external position mutation occurs during startup, health checks, tests, migration, or recovery. Keep all mutation routes out of ordinary health validation.
- Storage initialization/write failure makes production health unhealthy and rejects mutations; no memory/SQLite/JSON fallback is silently accepted.
- Restart and multi-instance tests prove ledger idempotency, recovery, and consistent state.

## Current disposition

**Not production-ready.** The REAL close bypass is blocked in this branch, but automated tests and the remaining identity, persistence, and route-boundary work are still outstanding. Keep this branch as a preparation branch. Do not configure a public Render service, connect live broker credentials, enable REAL environment variables, or migrate user data until the blockers above are implemented, reviewed, and tested.
