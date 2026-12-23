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

**Additional route found during follow-up review:** `POST /api/runtime/cycle` calls `SERVICE.run_mt5_cycle(...)` only when the selected mode/leverage checks do not block the cycle. The service requires `CONTROLADOR_EXECUTION_PROVIDER=ic_markets_mt5_demo`; the app default is `paper`, and the default provider creates a `PaperExecutor`. With the default provider, the MT5 cycle method rejects the request before running a cycle. If the DEMO provider is explicitly configured, the cycle can reach `TradingRuntime` and its `ExecutionGateway`; that gateway accepts only `ExecutionMode.DEMO` requests and still relies on market-data, kill-switch, readiness, risk-budget, and automation-admission checks. This is therefore a potentially mutating DEMO route under an explicit configuration, not a generic REAL route. It was not invoked. Do not use it as a health check or test it against the user's 26 external DEMO positions; use only an isolated fake/paper adapter in tests.

The separate REAL adapter is selected explicitly through `CONTROLADOR_EXECUTION_PROVIDER=ic_markets_mt5_real` and the REAL controller's prepare/confirm flow. The REAL close path remains fail-closed in this branch. The REAL adapter and all mutation methods were not invoked during this review. Production validation must prove each REAL and DEMO mutation route is denied when its respective execution mode is disabled.

### 3. DecisionStore silently degrades to memory

`analysis/decision_store.py` catches SQLite initialization and write errors. Initialization failure sets `database_path=None`; later save/load operations then behave as in-memory/no-persistence. This is acceptable for some local/test scenarios but is not acceptable as a production persistence guarantee. Production mode must fail closed and report unhealthy storage rather than silently accept writes that will be lost on restart.

### 4. Multiple persistence boundaries are still local

Operational memory, safety state, execution ledger, lifecycle, checkpoints, automation lifecycle, ecosystem preferences and notifications use JSON/SQLite local stores. The independent Supabase project has not been connected to these stores. A container restart or replacement can lose state unless a durable volume or remote database adapter is deliberately configured. A persistent disk alone does not solve multi-instance consistency or tenant isolation.

### 5. Tenant identity is not established by a header alone

The tenant-aware production storage interface is currently a contract/policy, not a verified Supabase adapter. The request boundary must derive subject and tenant from verified identity claims; it must not trust a tenant ID supplied by the browser. PostgreSQL RLS must independently enforce access using a least-privilege runtime role.

### 6. Read APIs are not protected by the mutation identity gate

The application-level identity check runs for `POST` requests (except the separately guarded internal update route). The inspected `GET` routes for `/api/memory`, `/api/statistics`, `/api/learning`, `/api/learning/resources`, `/api/learning/sources`, `/api/learning/observations`, and `/api/learning/activities` return data without an equivalent subject/tenant authorization check in this router. Before public or multi-user hosting, these reads must be authenticated and scoped to the verified subject/tenant; hiding links in the UI is not access control. Do not expose this branch as a public multi-user API until this is fixed and tested.

### 7. Learning records are process-memory only

`EcosystemService` initializes learning sources, resources, observations, activities, and attempts as Python dictionaries/lists. The inspected learning POST routes update those collections directly; no durable repository is wired for them. A process restart or container replacement loses those records. This is a separate gap from the decision SQLite store and the operational JSON files; all learning collections need a tenant-scoped durable adapter and restart tests before the learning area can be called persistent.

### 8. A non-empty identity header is not verified identity

`_authorize_remote_mutation` currently accepts any non-empty value in the configured `CONTROLADOR_TRUSTED_IDENTITY_HEADER` when remote access is required. It does not verify a JWT signature, issuer, audience, expiry, subject, or tenant claim, and it does not establish that the request came from a trusted proxy that strips client-supplied copies of that header. A client able to reach the app directly may be able to supply the same header. Therefore this setting alone is not authentication and must not be treated as an OIDC/JWT boundary. Before remote multi-user use, place the app behind an explicitly trusted identity-aware proxy that strips incoming identity headers and injects verified claims, or implement cryptographic token verification in the app. The verified subject and tenant must be bound to every data operation. Add negative tests for missing, forged, expired, wrong-issuer, wrong-audience, and cross-tenant identities. Do not enable public remote mutations based only on a header's presence.

### 9. Decision memory can silently lose data on persistence errors

`analysis/decision_store.py` catches SQLite initialization, save, and load errors. Initialization failure clears `database_path`; subsequent saves become no-ops and loads return an empty list. Save errors are swallowed. This behavior is acceptable only as an explicitly documented local/demo fallback; it is unsafe for authoritative hosted memory. Production startup must fail closed when the configured durable store is unavailable, and health/readiness must report persistence failure rather than returning success with lost writes. A future remote adapter should have integration tests for write/read across process restart, unavailable database, permission denial, and tenant isolation.

### 10. Lovable broker-memory UI and PTAX path still cross JavaScript Number

A read-only review of the published Lovable source confirms the exact-decimal issue reaches the UI and the FX bridge, not only the ingestion schema. `AutomaticMemory` currently declares monetary values as `number`, formats them with `toLocaleString`, and compares `net_profit` against numeric zero. `broker-ingestion.server.ts` parses the signed raw body with `JSON.parse`, reads PTAX through `response.json()`, types `cotacaoVenda` as `number`, and sends `p_rate` as a number to the current RPC. These paths must change together with the versioned report/ingestion RPCs; changing only the batch schema would leave precision loss in FX and rendering. The draft plan identifies these locations, but it remains unimplemented while the Lovable workspace is out of credits. Published code was not modified.

### 11. Broker sync cursor can move backwards

In published migration `drizzle/migrations/0005_automatic_trade_memory.sql`, the `broker_sync_states` upsert always replaces `cursor` with `EXCLUDED.cursor`, even though `last_source_at` uses `greatest(...)`. A delayed or replayed older batch can therefore preserve the newest timestamp while replacing the cursor with an older pagination position. This can cause repeated history scans or gaps depending on the provider's cursor semantics. Cursor advancement needs an explicit monotonicity/ordering contract (or provider-specific cursor comparison) and regression tests for out-of-order batches; do not assume opaque cursors are lexically sortable.

### 12. Broker HMAC permits short-window replay

In published `src/lib/broker-ingestion.server.ts`, `verifyBrokerSignature` authenticates `timestamp + newline + raw body` and accepts timestamps within a five-minute window. The handler has no durable nonce or request-receipt table that rejects a previously accepted signed request. Thus, a captured valid request can be replayed within that window. Operation upserts reduce duplicate operation rows, but they do not make the entire request one-time: sync-state updates and cursor replacement still run. Add durable request-level idempotency (for example, a unique receipt keyed by connection and signed-request digest/nonce) inside the same database transaction as ingestion, with replay tests. Do not rely on the five-minute timestamp window alone.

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
- Replayed signed broker-ingestion requests are rejected durably, including retries after process restart.
- Out-of-order broker batches cannot regress the provider sync cursor or silently skip historical pages.

## Current disposition

**Not production-ready.** The REAL close bypass is blocked in this branch, but automated tests and the remaining identity, persistence, ingestion-idempotency, cursor, and route-boundary work are still outstanding. Keep this branch as a preparation branch. Do not configure a public Render service, connect live broker credentials, enable REAL environment variables, or migrate user data until the blockers above are implemented, reviewed, and tested.


### 13. DecisionStore now has an opt-in fail-closed mode, but remains local SQLite

The branch adds `CONTROLADOR_DECISION_STORE_FAIL_CLOSED=1`. When enabled, initialization, save, and load failures raise a `RuntimeError` instead of silently degrading to an empty in-memory result. The default remains fail-soft for local/test compatibility. Regression tests cover missing database configuration, initialization failure, and runtime read/write failures. This is a meaningful guard against silent data loss, but the application still uses SQLite under `CONTROLADOR_RUNTIME_DIR`; it is not a remote PostgreSQL adapter and does not establish durable hosted persistence, multi-instance consistency, or tenant isolation. Do not treat this change as production readiness.


### 14. Remote API reads are now fail-closed pending verified identity

The branch now applies a remote-read gate to `GET /api/*` routes whenever `CONTROLADOR_REMOTE_ACCESS_REQUIRED=true`. The only public API exception is `GET /api/health/live`, which returns liveness only and does not query application state. Local loopback reads are allowed only with a configured local host name. Remote callers receive HTTP 503 until a verified OIDC/JWT identity provider is implemented. This intentionally makes the hosted UI's private API unavailable rather than exposing preferences, notifications, runtime status, or account-related state without user/tenant authentication.

Regression test: `test_remote_api_reads_are_blocked_until_verified_identity_is_configured` verifies remote API denial, local loopback access, and the liveness exception. This change does not implement authentication; it is a temporary fail-closed boundary. The new code and test require a successful CI run on the final test commit before being treated as validated.
