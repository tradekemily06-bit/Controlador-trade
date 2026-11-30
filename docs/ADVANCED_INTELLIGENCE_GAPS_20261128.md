# Advanced intelligence foundation — evidence and release gates (28 Nov 2026)

This register goes beyond the original seven work fronts. It distinguishes code present, code connected, and behavior actually proven. A merged PR, green unit test, or module name is not evidence of live market behavior.

## 1. Risk, exposure and position sizing

**Present:** risk manager and senior risk reasoning; fail-closed recommendation publication; a new Study research sizing operation accepts explicit tick size/value, quantity bounds/step, margin per quantity unit, account currency, stop distance, risk budget, existing portfolio risk, and explicit slippage/gap buffers. It rounds quantity down and blocks sizes below the provider minimum. Tests cover risk/margin caps, missing cost evidence and fail-closed behavior.

**Not yet proven:** the specification and cost provenance are caller-attested, not authenticated against live broker metadata; automatic account-currency conversion, provider contract discovery, portfolio correlation/concentration aggregation and actual stop-fill simulation are not connected. The sizing output is research-only and cannot be used as an order instruction.

**Acceptance:** authenticate provider-sourced instrument metadata and account-currency conversion; independently reconcile fees/fills; simulate adverse gaps and stop execution; aggregate correlated exposure; property-test long/short FX/CFD/crypto/index contracts. Missing or stale metadata must block sizing, never guess.

## 2. Replay, costs and statistical robustness

**Present:** chronological registered-strategy replay; tenant selection/holdout ledger with SQLite append-only guards; PSR/DSR, block bootstrap, rolling stability, cost stress and CSCV/PBO diagnostics; explicit cost model for spread, commission, slippage, swap, financing and conversion; new net-return robustness adapter.

**Connection added:** Study operation `evaluate_cost_adjusted_robustness` consumes aligned selection/OOS periods, complete per-period cost inputs, benchmark net returns and 2x-or-greater cost stress. Study also exposes `calculate_research_position_size` using explicit contract metadata and cost buffers. Both routes return no promotion or execution authority.

**Connection added:** the registered historical replay now accepts explicit per-trade quantity, capital-at-risk, contract tick metadata and complete per-lot spread/commission/slippage/swap/financing/conversion evidence. It converts simulated price P/L to the declared account currency, subtracts all supplied costs, computes net P/L, net win rate, net profit factor and net drawdown, and persists scalar net metrics in the tenant-scoped immutable trial ledger. Ambiguous and pending trades are excluded rather than assigned invented results; every resolved trade must have exactly one cost record.

**Not yet proven:** caller-attested costs and instrument metadata are not authenticated against live broker fills; this is still an OHLCV simulation, not bid/ask fill reconstruction. Actual spread dynamics, partial fills, queue position, financing timing, conversion-rate history and stop execution are not modeled. Statistical robustness promotion still requires aligned net benchmark/OOS periods and untouched holdout evidence.

**Acceptance:** replay emits each fill, units, contract spec, quote conversion, timestamps, spread, commission, slippage, swap/financing and fees; all converted into one account currency; benchmark costs reconciled; net selection and untouched OOS computed from immutable snapshots; every strategy variant counted for DSR/PBO; 30+ trades and 60+ periods remain minimum statistical gates, not guarantees.

## 3. News, calendar and cross-market context

**Present:** source-aware cached news evidence is injected into the analyzer; unverified reports block directional publication; economic-calendar cache is read through a separate tested provider; configured-source freshness, supported currency mapping, event matching and explicit coverage limits are surfaced.

**Not yet proven:** complete official publisher feed configuration, full article verification, independently corroborated facts, global calendar coverage, causal market impact, event surprise analysis, cross-asset lead/lag and source failover.

**Acceptance:** every item stores URL, source tier, publication/collection time, source identity, dedup fingerprint and verification state; distinguish scheduled/actual/forecast/revised values; compare release surprise only when units and consensus provenance are valid; link affected assets with explicit rationale; never infer direction from a headline or from the absence of matching headlines.

## 4. Calibration and degradation

**Present:** immutable tenant signal evidence and exact-next-candle directional outcome labels; evidence strength is explicitly not probability of profit; the gate refuses to fabricate confidence. Study now exposes a descriptive historical forecast-calibration evaluator with Brier score, log loss, expected calibration error, reliability bins and Wilson intervals. It requires outcome timestamps after forecast timestamps and explicit source provenance; net-profit mode requires `ALL_COSTS_RECONCILED`. It reports insufficient sample below the configured minimum (default 60) and never claims a calibrated model or permits promotion.

**Not yet proven:** an authenticated, persistent forecast registry and outcome feed; independent broker reconciliation of net P/L labels; a deployed probability-of-profit model; calibration slope/intercept, drift monitoring, regime-specific sample sufficiency and production disablement on degradation. The current evaluator is descriptive and caller-attested, not an autonomous calibration pipeline.

**Acceptance:** reconcile fills and financial outcomes from an authenticated provider adapter; define outcome horizon and costs before training; split by time and tenant; use untouched calibration and test windows; reliability diagram, Brier score, calibration slope/intercept, confidence intervals, minimum samples, drift detection and automatic disable on degradation. Never translate directional hit rate into profit probability.

## 5. Durable learning and tenant isolation

**Present:** tenant decision memory, immutable signal evidence/outcome stores, tenant strategy trial ledger and P128/P138/P139 handoff components. P51 distinguishes `MATCHED_NOT_AUTHENTICATED` from `VERIFIED`; P49 MATCHED remains a comparison of caller-supplied fields. A new `TenantOperationLearningStore` is wired into the standalone runtime and P139 boundary. It persists post-operation notes under tenant/subject scope in the backed-up signal-evidence database, is idempotent per cycle, rejects conflicting replays, maintains a per-owner SHA-256 chain, verifies the chain on reads, and blocks row UPDATE/DELETE with SQLite triggers. Unauthenticated outcomes are retained as `INVESTIGATION_ONLY_UNVERIFIED`; they cannot become learning evidence.

**Not yet proven:** a trusted provider adapter that independently authenticates operation IDs, fills, account identity and net financial results. The durable journal is an investigation archive, not a trained model or strategy learner. Provider-authenticated outcomes and validated learning promotion remain blocked.

**Acceptance:** server-side provider adapter signs/binds source identity, account/connection and operation ID; persist only reconciled outcomes; immutable audit hash; tenant/subject isolation; idempotency; retention and deletion policy; do not train on user-entered or unverified outcomes.

## 6. Providers, runtime, notifications and app lifecycle

**Present:** provider abstraction, tenant connection sessions, timeframe workers, news/calendar pollers, tenant notification dispatcher/outbox, encrypted tenant Web Push subscription storage, authenticated WSGI registration/revocation routes, an authenticated VAPID public-key route, a browser opt-in helper that prompts only when explicitly invoked, and a service worker that maps outbox messages to stable notification tags. Runtime accepts host-managed push registry, public-key provider and delivery sink; outbox worker is started only when a durable sink is injected.

**Not yet proven:** the hosted Lovable frontend actually loads and invokes the browser helper from a user-gesture preference action; the service worker is hosted on the same HTTPS origin as the frontend; host deployment supplies production PostgreSQL/KMS, VAPID keys and push sink; external push delivery while the app is closed on supported browsers/devices; worker continuity through deploy/restart; retries, dead-letter and token expiry handling in production; multi-replica leases against a real deployment.

**Acceptance:** live provider contract tests with stale/disconnect/reconnect cases; heartbeat and bounded data age; idempotent event delivery; push subscription encryption and key rotation; service-worker/browser tests with app closed; worker restart and duplicate delivery tests; production-like backup/restore and multi-replica fencing.

## 7. Legacy feature audit and Lovable acceptance

**Present:** #534 carries the six-area contract, module map and retroactive foundation ledger. No new visible area is introduced by the cost adapter.

**Not yet proven:** every mapped P1–P149 capability is recovered, implemented, integrated and accepted in the actual hosted Lovable app. Historical references P1–P22 remain partially recovered; code presence is not proof of product behavior.

**Acceptance:** reconcile each feature ID to source file, runtime route, owning area/internal capability, tests, data dependency, deployment requirement and observed result. Compare the hosted app against the approved interface without changing its layout. Confirm all six visible areas and all mapped capabilities; report unresolved source history rather than inventing it.

## 8. Additional cross-cutting gates

- **Data lineage:** every recommendation binds to provider/account, instrument, timeframe, closed candle, receipt time, freshness, integrity, snapshot fingerprint and strategy version.
- **Time and sessions:** exchange/market sessions, DST, holidays, broker server timezone and early closes; unknown sessions fail closed.
- **Concurrency:** idempotent cycle IDs, per-tenant locking, bounded queues, backpressure and no cross-account candle resolution.
- **Security:** least privilege, secrets outside logs, authenticated tenant context, CSRF/CORS/rate limits, webhook replay protection, dependency audit and key rotation.
- **Observability:** structured traces across poll → normalize → validate → analyze → evidence review → notification; metrics for latency, stale data, source failures, duplicate events and queue age.
- **Recovery:** migrations, crash recovery, backup verification, restore drills, schema compatibility and single/multi-replica topology checks.
- **Product truth:** distinguish calculated, caller-asserted, provider-asserted, independently verified and statistically calibrated evidence.

## Current branch and validation

- Active integration PR: [#534](https://github.com/tradekemily06-bit/Controlador-trade/pull/534), draft and unmerged.
- The net-cost adapter and Study route are implemented on the branch; exact-head CI is the acceptance gate.
- No merge, deployment, UI change, live-order capability or REAL-mode enablement is authorized by this work.


## Latest calibration increment — 28 November 2026

- Added `analysis/forecast_calibration.py` and regression tests for Brier score, log loss, expected calibration error, reliability bins with Wilson intervals, minimum sample gating, unique forecast IDs, timezone-aware forecast/outcome ordering, and explicit net-cost reconciliation status.
- Connected the evaluator to the existing Estudo operation `evaluate_forecast_calibration`; it does not add a visible area, persist unverified records, create forecasts, claim calibrated probability, promote strategies, or authorize execution.
- Provenance remains caller-attested. Authenticated provider reconciliation, durable forecast/outcome capture, calibration drift monitoring and production acceptance remain open.
- Code commits: `6dc87b7e3a2293601362be92505381f35f2e1327`, `d99c93f28fb34b2824acb0bf0c9e00ac2583f2d7`, `c64b5a90803359f82a5b5fb732e6b09aefa757bf`, `c6e0aeb981d79e145346ba914aa0068844bbf23a`. A fresh exact-head CI run is required.


## Latest replay-cost increment — 28 November 2026

- Added `analysis/costed_replay_metrics.py`: per-resolved-trade net P/L accounting using provider-defined tick metadata, explicit quantity/capital-at-risk and complete per-lot cost evidence in one account currency.
- Connected optional cost inputs through `evaluate_and_record_trial`, registered strategy replay, and the existing Estudo replay routes. Net scalar metrics are included in the tenant-scoped immutable trial ledger; detailed cost provenance remains in the returned result. Missing or partial cost inputs are rejected; ambiguous/pending trades are excluded and zero resolved trades are labelled `NO_RESOLVED_TRADES`.
- Added unit and ledger integration tests. Provenance is still caller-attested; actual broker fills, historical bid/ask and independently reconciled fees remain unverified.
- Code commits: `85ade74c7e870cda8fb2556e262f99e02f9105eb`, `b1c169c2b1e7f649a435d0c7e3193a18cd2c76d2`, `82aa1679d36ac9f67cfc58a1b7f8faea9f0c5208`, `786c090993b49f66d55d51a1cd376ad181292b6f`, `46b18077ca45112d11b8b21199ae5bdb3fcaad91`, `c51a627c920133e46b6425ed6280b69110181de5`, `3f41d67521a2b98a75382bc32cdcf55d7ed3692a`, `e507b32a8f22408811e91b477ef49c7217f6307d`, `da31d206f6ba356d38aa30bcc505bc3f50bfc01a`. Fresh exact-head CI is required.


## Learning provenance hardening — 28 November 2026

- Corrected P51: `ReconciliationState.MATCHED` now maps to `MATCHED_NOT_AUTHENTICATED`, not `VERIFIED`. The current P49 comparator checks equality of supplied fields and cannot authenticate the broker/source.
- Updated P52/P128/P138/P139 regression tests so matched caller assertions do not become learning evidence. `VERIFIED` remains reserved for a future independently authenticated provider adapter.
- This closes a provenance misclassification, not the complete learning front. Provider-authenticated outcomes and durable tenant-scoped learning remain open.


## Durable post-operation journal — 28 November 2026

- Added `analysis/tenant_operation_learning_store.py` and tests for tenant/subject isolation, idempotent cycle retries, immutable conflicts, append-only database triggers, hash-chain continuity and tamper detection.
- Wired `PostDemoLearningBoundary` to optionally persist P139 results when a trusted `TenantContext` is supplied; standalone runtime now creates the store in the already backed-up `tenant-signal-evidence.sqlite3` database.
- Foundation readiness now checks the journal table schema. Only future explicitly `VERIFIED` evidence can be marked learning-eligible; P49 MATCHED remains investigation-only. No strategy is trained or altered by this journal.
- Code commits: `5382ea809539b56d3dc55f0768c8ed841f3409e6`, `b1839879ebd92ec98ec42775a1a6d5b090bd2e4c`, `0f35dfaf7845b7f0e9cda4d2c52f3ecf1c0aef66`, `f55d521068b92417527e07e6f440a7859dc8c770`, `ea9a4e9966d424ad6cd720ad1a63edd520dfaf7a`, `8c87aa45ecbf026e663a509abd0629701f3fe750`, `d93d36e36cec4123bc5c60e6e538c032fe064781`, `ff918a6b14a8e92661491f4583fd8ac91db37fac`, `351bdec1bf5fa43ff85bd316b635813b60b09a07`. Fresh exact-head CI required.


## Web Push client/API connection increment — 28 November 2026

- Added an authenticated `GET /api/push/public-key` route that returns only a validated VAPID public key; subscription registration/revocation remains owner-scoped and mutation-authorized.
- The standalone runtime accepts a host-managed public-key provider, and the WSGI application passes it to the push subscription boundary. The Web Push factory now returns the validated public-key provider with its registry and delivery sink.
- Added `web/push-subscription.js`: explicit `ControladorPush.subscribe({accessToken, apiBaseUrl})` and `unsubscribe({accessToken, apiBaseUrl})` methods; no automatic permission prompt, subscription or UI changes. It supports an explicitly configured HTTPS API origin. The Lovable frontend can call the helper from its existing notification preference action.
- Fixed service-worker payload mapping: the sink sends `message` and `notification_id`; the worker now displays the bounded message and deduplicates using that notification ID.
- Tests cover public-key route authorization/configuration, browser opt-in boundaries and service-worker payload mapping. Production credentials, hosted frontend integration, same-origin service-worker deployment and closed-app device delivery remain unverified.


## Robustness assessment persistence — 28 November 2026

- Added `tenant_strategy_robustness_assessments` to the existing tenant strategy ledger database with owner/experiment/assessment identity, canonical JSON payload, SHA-256 digest and timestamp.
- SQLite triggers reject UPDATE/DELETE. The API accepts only results with `execution_authorized=false` and `promotion_allowed=false`; identical retries are idempotent and conflicting assessment IDs are rejected.
- Study now persists `evaluate_cost_adjusted_robustness` results when experiment_id and assessment_id are supplied and exposes `cost_adjusted_robustness_history` for owner-scoped reads. Missing IDs remain explicitly `NOT_RECORDED_IDENTIFIERS_REQUIRED`.
- Foundation readiness checks the new table schema. Tests cover persistence, history, tenant isolation, idempotency, conflict rejection and append-only behavior.
- Statistical promotion, authenticated benchmark/cost data and calibrated probability remain separate, unclosed gates.


## Strategy trial ledger immutability hardening — 28 November 2026

- Added SQLite UPDATE/DELETE rejection triggers to the existing tenant selection/holdout trial table, matching the immutable robustness-assessment table. This prevents direct row mutation through the normal database connection, in addition to the existing application-level duplicate/conflict checks.
- Regression tests verify that selection/holdout rows and robustness assessments reject updates and deletes. No promotion or execution authority is introduced.


## Calendar authority hardening — 28 November 2026

- Economic calendar ingestion now requires every configured publisher to be explicitly `OFFICIAL_PRIMARY` and declare allowed hosts. Media/commentary sources cannot be configured as calendar authorities.
- Official source schedule links and the host adapter acceptance contract are documented in `docs/ECONOMIC_CALENDAR_SOURCE_CONFIGURATION.md`.
- This hardens source trust but does not create live adapters for each institution or prove global calendar coverage.
