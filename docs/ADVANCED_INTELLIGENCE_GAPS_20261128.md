# Advanced intelligence foundation — evidence and release gates (28 Nov 2026)

This register goes beyond the original seven work fronts. It distinguishes code present, code connected, and behavior actually proven. A merged PR, green unit test, or module name is not evidence of live market behavior.

## 1. Risk, exposure and position sizing

**Present:** risk manager and senior risk reasoning; fail-closed recommendation publication; a new Study research sizing operation accepts explicit tick size/value, quantity bounds/step, margin per quantity unit, account currency, stop distance, risk budget, existing portfolio risk, and explicit slippage/gap buffers. It rounds quantity down and blocks sizes below the provider minimum. Tests cover risk/margin caps, missing cost evidence and fail-closed behavior.

**Not yet proven:** the specification and cost provenance are caller-attested, not authenticated against live broker metadata; automatic account-currency conversion, provider contract discovery, portfolio correlation/concentration aggregation and actual stop-fill simulation are not connected. The sizing output is research-only and cannot be used as an order instruction.

**Acceptance:** authenticate provider-sourced instrument metadata and account-currency conversion; independently reconcile fees/fills; simulate adverse gaps and stop execution; aggregate correlated exposure; property-test long/short FX/CFD/crypto/index contracts. Missing or stale metadata must block sizing, never guess.

## 2. Replay, costs and statistical robustness

**Present:** chronological registered-strategy replay; immutable tenant selection/holdout ledger; PSR/DSR, block bootstrap, rolling stability, cost stress and CSCV/PBO diagnostics; explicit cost model for spread, commission, slippage, swap, financing and conversion; new net-return robustness adapter.

**Connection added:** Study operation `evaluate_cost_adjusted_robustness` consumes aligned selection/OOS periods, complete per-period cost inputs, benchmark net returns and 2x-or-greater cost stress. Study also exposes `calculate_research_position_size` using explicit contract metadata and cost buffers. Both routes return no promotion or execution authority.

**Not yet proven:** actual replay fills and position sizing are not automatically costed. Costs and benchmark net status are caller-attested, not independently authenticated. Existing OHLCV replay remains gross of execution costs.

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

**Present:** tenant decision memory, immutable signal evidence/outcome stores, tenant strategy trial ledger and legacy P128/P138/P139 learning handoff components.

**Not yet proven:** a single durable post-operation learning lifecycle connected to broker-reconciled financial outcomes. P138/P139 still accept explicit observations and their `MATCHED` state means the supplied fields match; it does not independently authenticate the observation source.

**Acceptance:** server-side provider adapter signs/binds source identity, account/connection and operation ID; persist only reconciled outcomes; immutable audit hash; tenant/subject isolation; idempotency; retention and deletion policy; do not train on user-entered or unverified outcomes.

## 6. Providers, runtime, notifications and app lifecycle

**Present:** provider abstraction, tenant connection sessions, timeframe workers, news/calendar pollers, tenant notification dispatcher/outbox, Web Push server/client foundation, backup and readiness controls.

**Not yet proven:** all target brokers connected with stable contracts; hosted worker continuity through deploy/restart; external push delivery while app is closed on supported browsers/devices; retry, dead-letter and token expiry handling in production; multi-replica leases against a real deployment.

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
