# Implementation completion ledger — 28 November 2026

This ledger is the continuity register for all work already started in the standalone Ecossistema. It is additive: it does not replace existing modules, prior decisions, or the approved Lovable interface. A feature is not complete merely because code or a draft PR exists.

## Non-negotiable product decisions

- One standalone, broker-neutral application; no EA dependency.
- Preserve the existing Lovable interface exactly. No redesign, renamed sections, new navigation area, or fake live values.
- Exactly six visible areas, in order: Cabine de Comando; Análise; Estudo; Reserva Fiscal; Assistente do Ecossistema; Central.
- Decision memory, learning, context graph, audit and orchestration are internal capabilities, not extra visible areas.
- Keep all mapped modules and existing capabilities. Reuse and integrate them in their correct areas; do not delete, silently omit, duplicate, or replace them with placeholders.
- Assistente do Ecossistema remains read-only: no orders and no movement of money.
- No FOMO or urgency manipulation.
- SIMULAÇÃO remains the operating mode. REAL dispatch, order submission and money movement remain disabled in this foundation.

## Repository continuity audit

| PR | Branch | Base | Scope | Integration status |
|---|---|---|---|---|
| [#529](https://github.com/tradekemily06-bit/Controlador-trade/pull/529) | feat/unified-intelligence-standalone-app | main | Standalone application, shared intelligence, assistant, fiscal queues, decision/learning persistence, notifications, API/PWA foundation | Open draft; foundational parent |
| [#531](https://github.com/tradekemily06-bit/Controlador-trade/pull/531) | work/multi-provider-foundation | #529 branch | Tenant-isolated provider sessions, MT5 relay, TradingView alerts, cTrader read-only/OAuth/live market streams, timeframe workers, outcome evidence, tenant notifications | Open draft; inherited through #533 |
| [#532](https://github.com/tradekemily06-bit/Controlador-trade/pull/532) | work/foundation-readiness-audit | #531 branch | Identity/storage readiness, SQLite backup/restore and multi-replica topology guard | Open draft; sibling source. Its relevant code, tests and deployment documentation have been reconciled into #534; do not merge this sibling independently |
| [#533](https://github.com/tradekemily06-bit/Controlador-trade/pull/533) | fix/webpush-encryption-key-readiness | #531 branch | Authenticated browser push routes, encrypted PostgreSQL subscription storage, pywebpush sender, browser client/service worker | Open draft; direct base of #534 |
| [#534](https://github.com/tradekemily06-bit/Controlador-trade/pull/534) | fix/six-visible-areas-memory-capability | #533 branch | Six-area contract, memory as internal capability, news event triage, foundation-readiness reconciliation, backup/restore hardening and advanced-intelligence acceptance target | Active integration candidate; open draft, unmerged |

Integration path: #529 -> #531 -> #533 -> #534. #532 is a sibling of #533, not an ancestor; its relevant foundation changes have been manually reconciled into #534 with tests and documentation. Do not merge drafts automatically or merge #532 separately without reconciling duplicate changes.

## Front 1 — Foundation, persistence, identity and runtime

- [x] Reconcile the #532 readiness audit into the active #534 integration branch: tenant market-data and TradingView stores, MT5 relay tokens, TradingView webhook secrets, cTrader OAuth state/token stores, tenant signal evidence/outcomes, fenced notification outbox schema, scheduled-backup status, expanded read-only store/schema checks, trusted-identity status, and restore verification/regression tests are present on the branch.
- [x] Expand the SQLite backup allowlist for tenant market monitor, TradingView alert history, MT5 relay tokens, TradingView webhook secret hashes, cTrader OAuth state/token stores, tenant signal evidence/outcomes, tenant forecast audit, optional security audit, owner-scoped news evidence and economic-calendar observations. Optional stores report NOT_INITIALIZED when unused rather than false backup failures.
- [x] Add read-only integrity/schema checks for signal evidence, forecast audit, security audit, news evidence and economic-calendar stores. Optional stores report MISSING without degrading required-store readiness; if present, schema and integrity are checked.
- [x] Reconcile the full SQLite backup allowlist with the standalone readiness inventory: all 18 database IDs now have matching filenames and schema checks; all six optional stores share the same optional/not-initialized semantics.
- [x] Verify backup restore on an isolated temporary copy, without modifying the live database; reject corrupt and symlink backup inputs in automated tests.
- [ ] Verify one production-grade shared database, migrations, tenant isolation, durable audit, distributed leases and transaction boundaries; SQLite remains single-host/single-runtime only.
- [x] Integrate the injected economic-calendar polling worker into StandaloneRuntime startup/shutdown and failed-startup cleanup; a stuck worker keeps the runtime process lock held.
- [x] Add the RSS news-evidence polling worker to StandaloneRuntime when both a configured RSS provider and trusted owner-scoped correlator are present. It starts immediately, polls at a bounded interval, records redacted status, and participates in shutdown/failed-startup lock handling.
- [ ] Verify hosted worker supervision across host restart/deployment replacement, backup retention, off-host copies and an actual operational restore drill.
- [ ] Configure production identity, session/token policy, TLS, CORS/CSRF where applicable, rate limits, secret rotation and KMS/envelope encryption.
- [ ] Verify no hidden order or money-movement route is exposed by the read-only assistant or analysis modules.
- [ ] Publish a production readiness report distinguishing implemented, configured, connected, live-tested and production-validated.

## Front 2 — Broker/provider integrations and real-time cycles

- [x] Implement tenant/subject/account-scoped provider sessions, per-account candle-close subscriptions, bounded concurrent analysis workers, result history, idempotency and signal expiry in code.
- [x] Implement MT5 relay onboarding with hashed one-time token storage, per-connection routes, DEMO-only first-batch binding and account identity checks in code.
- [x] Implement TradingView tenant-scoped webhook secrets, replay protection and alert history in code; TradingView remains an alert-event channel, not a continuous candle feed.
- [x] Implement cTrader read-only OAuth orchestration, accounts-scope enforcement, encrypted-token vault contract, DEMO-account selection, live spot/trendbar stream handling, closed-candle analysis binding and fail-closed reconnect paths in code.
- [ ] Validate MT5 relay on an actual DEMO terminal, including local agent install, account binding, HTTPS secret, replay protection, freshness, candle continuity, reconnect and server receipt.
- [ ] Validate cTrader OAuth with a real Spotware app and DEMO account, production KMS-backed token storage/refresh/revocation, real handshake, streaming quotes and closed trendbars.
- [x] Add M10 signal lifecycle/expiry regression coverage alongside M1, M5 and M15.
- [x] Add provider-clock boundary calculation and an injectable account-scoped clock hook. Intraday cycles can use provider timestamps; stored/compared candle-open timestamps normalize to UTC. Regression tests cover UTC+3 provider time and M1/M5/M10 boundaries.
- [x] Fail closed for D1/W1 in both single-provider and tenant/account monitors unless a verified provider session-calendar callback returns the exact last closed candle-open time. The single-provider monitor exposes `D1_W1_FAIL_CLOSED` readiness and records `DATA_UNAVAILABLE` without terminating the worker.
- [ ] Wire authenticated MT5/cTrader provider clocks and verified session-calendar callbacks to real adapters; verify DST, holidays, early closes, weekend reopen and candle timestamps against DEMO accounts. The new callback contracts are injectable but are not yet connected to live broker session calendars.
- [ ] Test M1, M5, M10 and every interval shown in the app against each provider's actual symbol catalogue and session rules; parser support alone is not evidence.
- [ ] Verify cycle timing, candle-close boundaries, latency, expiry, provider outage, reconnect, process restart and notification deduplication against real provider sessions.
- [x] Keep D1/W1 fail-closed until verified provider session calendars and next-session boundaries are wired into analysis; do not substitute UTC midnight/Monday boundaries.
- [ ] Document provider-specific unsupported symbols/intervals instead of promising universal compatibility.

## Front 3 — Intelligence, news, modules, notifications and interface wiring

- [x] Implement conservative news headline triage with source provenance, timestamps, source allowlisting, macro relevance matching and affected-asset mapping. Classification does not infer sentiment, direction or probability.
- [x] Wire the source-aware evidence correlator into EcosystemService news responses. StandaloneRuntime accepts an optional correlator, verifies that its SQLite store is scoped to the configured local tenant/subject and resides at the backup-covered `news-evidence.sqlite3` path, and exposes evidence processing through the existing Análise response. Host source-policy provisioning and Lovable acceptance remain open.
- [x] Add `NewsPollingWorker` to poll up to 50 configured RSS headlines at a bounded interval (default 60 seconds, minimum 30), persist through the trusted correlator, isolate item-level errors and expose local readiness. It never fetches full articles or confirms facts automatically; if the provider reports stale/unavailable, the worker skips ingestion rather than persisting old headlines.
- [x] Add source-aware news evidence clustering: trusted publisher identity/tier/hosts, HTTPS URLs, aware timestamps, same-publisher duplicate suppression and cross-publisher review candidates marked `UNVERIFIED_REPORT`. The owner-scoped append-only SQLite store persists across restarts; source independence, article truth and market direction are never inferred. Multi-replica storage and screen-by-screen frontend acceptance remain open.
- [x] Add strict economic-calendar event normalization with publisher-scoped IDs and source tier bound from trusted host configuration (never from provider payload), HTTPS provenance, timezone-aware scheduled/observed timestamps, explicit impact/status, actual/consensus/previous/revised-previous fields, strict type validation, duplicate-ID rejection, and HTTPS source-host enforcement against an allowlist supplied by trusted host configuration. Provider payloads cannot choose their own publisher identity, trust tier or arbitrary provenance domain. Missing values remain null; cross-source fingerprints are candidates only and never auto-merge events.
- [x] Add an injectable economic-calendar ingestion service and append-only SQLite observation store. It applies trusted publisher identity/tier/host policy, preserves publisher event identity, makes repeated observations idempotent, stores revisions separately and never invents absent values.
- [x] Add `EconomicCalendarPollingWorker` for host-injected fetchers registered under trusted source IDs. It isolates source failures, records redacted source status, runs immediately and on a bounded interval, and has start/stop/status lifecycle. StandaloneRuntime can start/stop it and keeps the SQLite process lock while it is active.
- [x] Wire read-only calendar retrieval into the existing Análise area through its existing route contract; missing storage returns NOT_CONFIGURED, and stored observations are explicitly not labelled live or freshly updated. No new visible area or UI redesign was added.
- [ ] Supply and validate official primary-source calendar adapters (for example central banks and statistical agencies), wire their source policies/fetchers into the polling worker, and run the worker under hosted supervision. The worker is an adapter scheduler, not an official feed implementation. Move observations to the shared production database before multi-replica use.
- [ ] Expand news beyond headline triage: article verification, duplicate clustering, independent-source corroboration and conflicting-report handling.
- [ ] Add a structured economic-calendar ingestion pipeline from official primary sources, with timezone, release time, actual/consensus/previous values, revisions, impact and source links. Do not invent missing consensus or release data.
- [ ] Build event-to-asset context and cross-market relationships; do not infer price direction from keyword matches or a single headline.
- [x] Add a tenant/subject-scoped immutable strategy-trial ledger in the existing backed-up signal-evidence SQLite database. It records selection trials, dataset SHA-256 fingerprints, strategy versions, evaluation windows, timestamps and scalar diagnostics; supports idempotent retries and deterministic SHA-256 record identifiers.
- [x] Enforce a single chronological holdout evaluation per experiment: a holdout requires prior selection trials, must use a different dataset fingerprint, must start strictly after every selection window, and freezes further selection. The ledger is exposed as an internal Estudo operation using only the trusted runtime tenant identity.
- [x] Add an Estudo operation that runs the existing `HistoricalValidationEngine` over validated chronological OHLCV candles, computes realized backtest diagnostics, fingerprints the exact candle payload and persists selection/holdout metrics in the tenant-scoped ledger. Integration tests verify the six-area dispatcher, trusted host-injected tenant identity, tenant isolation and fail-closed behavior when identity is absent. The decision stream is still caller-supplied and explicitly labelled unverified; this does not yet prove that decisions were generated by a versioned strategy implementation.
- [ ] Connect the evaluator to immutable provider candle snapshots and versioned in-repository strategy functions; add `evaluate_strategy_robustness` outputs, effective-trial-count derivation and complete selection/holdout/backup-restore acceptance. Do not accept a caller-supplied decision stream as proof of strategy quality.
- [ ] Add a complete Estudo workflow/API acceptance test covering selection, holdout, diagnostics, tenant isolation, backup/restore and frontend contract without changing the Lovable interface.
- [ ] Keep all existing module inventory and map every item to one of the six approved areas or internal infrastructure; record owner-facing behavior and API route.
- [ ] Connect existing Lovable controls to real API contracts without changing appearance; complete screen-by-screen network acceptance and error/empty/stale/loading states.
- [ ] Complete adversarial synthesis: supporting evidence, counterevidence, source conflicts, missing evidence, alternative explanations and explicit abstention.
- [ ] Keep probability unavailable until representative out-of-sample outcomes, calibration diagnostics and drift gates pass; an evidence score is not a win probability.
- [ ] Version rules/models and retain provenance, forecasts, corrections and outcomes; evaluate changes out of sample and make them reversible.
- [x] Implement Web Push building blocks in code: tenant-scoped registration/list/revocation routes with host callbacks, endpoint host allowlisting, AES-GCM subscription-store adapter over an injected durable tenant backend, injected VAPID sender, and tenant notification sink/outbox components.
- [ ] Complete production Web Push activation: sender-side DNS/IP validation and pinning, redirect suppression, deployed durable backend/KMS and VAPID secrets, verified identity/CSRF callbacks, hosted worker wiring, delivery/retry/dead-letter telemetry, and Android/iOS tests with the app/browser closed. RSS feed DNS/IP pinning and redirect suppression are implemented separately; they do not satisfy the Web Push sender requirement.
- [ ] Ensure market, calendar, notification and backup workers run under hosted supervision when the user's PC/app is closed; local process threads do not provide always-on operation.
- [ ] Verify Reserva Fiscal Brazil and Exterior queues, persistence, identity/ownership, reconciliation and recovery; verify assistant remains strictly read-only.
- [ ] Verify the minimal/secret mode shows only the intended signal and evidence score without changing the main interface or inventing probabilities.

## Modules explicitly retained and integrated in this continuation

The following recently added modules are part of the same application foundation; none is a new visible navigation area:

- `analysis/news_event_intelligence.py` — conservative headline event/category and affected-asset triage only; no sentiment, direction or probability.
- `analysis/news_evidence_corroboration.py` — trusted publisher provenance, duplicate suppression and cross-publisher review candidates; candidate matches remain unverified.
- `integration/rss_news_provider.py` — configured RSS/Atom ingestion; feed and article destinations are allowlisted, redirects are rejected, HTTPS ports/timeouts are bounded, DNS answers are checked for public routability and the HTTPS socket is pinned to the validated IP while TLS SNI/hostname verification retains the configured publisher host.
- `EconomicCalendarPollingWorker` — host-injected trusted-source polling with per-source status, failure isolation, and StandaloneRuntime lifecycle integration; official publisher adapters remain host-supplied.
- `NewsPollingWorker` — bounded RSS headline polling and owner-scoped evidence ingestion, started/stopped by StandaloneRuntime when both trusted correlator and configured RSS provider exist; hosted supervision and source policies remain deployment requirements.
- `SQLiteNewsEvidenceStore` and `SQLiteEconomicCalendarStore` — owner-scoped news evidence and publisher-scoped calendar observations, both covered by local backup/readiness checks when stored at the documented runtime paths.
- `analysis/economic_calendar.py` and `integration/economic_calendar_ingestion.py` — strict publisher-scoped event normalization, revision history and append-only local observations; official feed adapters and hosted scheduling are still pending.
- `data/provider_clock.py` — provider-time candle boundary calculations for supported intervals; actual authenticated provider clock wiring remains pending.
- `core/unified_intelligence.py` — one shared intelligence coordinator across the six areas; the eight research-grade intelligence layers remain an acceptance target, not a claim of ASI/AGI.
- `core/sqlite_backup_service.py` and `core/sqlite_backup_scheduler.py` — local backup/isolated restore primitives; off-host backup and hosted scheduling remain release gates.
- Web Push components — tenant registry/routes, encrypted PostgreSQL adapter contract, VAPID sender and tenant outbox/sink. They remain disabled until sender DNS/IP pinning, redirect suppression, real KMS/secrets, hosted worker and device acceptance are proven.

## Advanced intelligence acceptance

The target is research-grade, ASI-inspired engineering, not a claim of actual ASI/AGI or infallibility. Completion requires measurable source integrity, independent evidence channels, temporal context, cross-asset context, adversarial synthesis, calibrated forecast evaluation, persistent versioned learning, drift monitoring, explanations and safe abstention. Intelligence must never grant itself execution authority.

## Current verification boundary

- Active integration PR: [#534](https://github.com/tradekemily06-bit/Controlador-trade/pull/534), branch `fix/six-visible-areas-memory-capability`, base #533. PR is open, draft and unmerged. The #532 sibling's relevant readiness changes are reconciled here; do not merge #532 separately.
- Current tested code head: `fc832dc469378dd0383ffaf9bad528612ead0d2b`.
- CI run [46117473484](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46117473484): the CI job, full test job and Windows PowerShell validation passed on this exact code head. P1.9, full suite, dependency audit, Python compilation, production and analyst container builds/health smokes all passed. Required commit-status publication was queued and Semgrep was still running at the time of this update.
- Backup/readiness inventory now matches for all 18 SQLite database IDs. Runtime-created database paths all map to a backup and readiness entry; optional forecast audit, security audit, signal evidence, news evidence, calendar and cTrader/legacy stores are explicitly non-fatal when absent.
- D1/W1 guard prevents UTC fallback in both monitor paths. Real MT5/cTrader session calendars and provider clock callbacks remain unconnected and must be verified against DEMO provider evidence.
- RSS security hardening rejects redirects in the default client, non-standard HTTPS ports, credentials/fragments, unbounded/non-finite timeouts and article links outside trusted publisher hosts. DNS/IP pinning and DNS-rebinding protection remain open. This RSS change does not prove Web Push sender redirect/DNS safety.
- Economic-calendar and news polling workers are process-lifetime workers. Official primary-source calendar adapters, trusted news source policies, hosted supervision and deployment-level continuity remain unconfigured.
- News polling does not persist headlines when the RSS provider reports stale/unavailable; evidence ingestion requires a configured provider and trusted correlator. The worker does not fetch full articles or confirm facts.
- News evidence and calendar observations use local SQLite in this runtime path. They remain single-host/single-runtime, not production shared multi-tenant storage.
- Live MT5/cTrader handshakes, each provider's actual symbol/timeframe catalogue, production shared DB/KMS/identity, hosted worker continuity, external push delivery with the app/browser closed, and Lovable screen-by-screen API acceptance remain unverified.
- No merge, deployment, production activation or Lovable UI modification was performed. SIMULAÇÃO remains the only enabled operating mode; REAL/order/money-movement routes remain disabled.

## Definition of done

Nothing is closed merely by being listed or implemented. Each checkbox needs a linked code change, automated tests, integration evidence, operational evidence where relevant, and a clear status. Release requires the combined PR chain, no dropped #532 changes, all three fronts accepted, all six areas connected without visual changes, live data and notifications demonstrated, security/restore checks passed, and owner acceptance.


## CI confirmation — exact PR tip, 28 November 2026

- GitHub Actions run [46117623610](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46117623610) completed successfully for PR tip `1980b696b6e2780a27aa5be064cc34fbb88454c7`.
- All four workflow jobs passed: P1.9 robustness + full test suite + dependency audit + Python compilation + production/analyst container builds and health smokes; Windows PowerShell validation; protected-branch compatibility; required commit-status publication.
- This closes the previously pending CI confirmation for the current PR tip. It does not prove live broker sessions, official calendar adapters, shared production storage/KMS, hosted worker continuity, real-device push delivery, or Lovable end-to-end acceptance.
- PR #534 remains draft, open and unmerged. No deployment, REAL activation, order route, or frontend change was performed.


## Three-front continuation — 28 November 2026

### Analysis and intelligence
- NewsPollingWorker no longer advances `last_success_at` when one or more returned items fail URL validation or evidence ingestion. A partially processed poll remains `PARTIAL` and does not mask a degraded evidence pipeline as fully successful.
- Added regression coverage for partial rejection and for a valid empty live poll.

### Connections and market data
- MarketDataProviderRegistry now supports a host-configured provider heartbeat freshness window (1–3600 seconds) and future-clock tolerance (0–30 seconds), with finite-number and boolean rejection.
- The default remains 30 seconds of heartbeat age and 5 seconds of future tolerance. Deployments can match the threshold to a provider's actual heartbeat cadence rather than falsely marking a slower but healthy adapter stale.
- Added tests for a 45-second heartbeat under a 60-second configured threshold and invalid configuration values. This changes connection health classification only; it does not establish a broker handshake or market-data feed.

### Notifications and infrastructure
- NotificationOutboxWorker now rejects booleans, NaN, infinity and out-of-range poll intervals; accepted interval is 0.1–3600 seconds.
- Stop timeout is now validated as a finite value from 0–60 seconds, preventing malformed runtime configuration from crashing the worker shutdown path.
- Added regression tests for both timing boundaries.

### Validation boundary
- Code commits: `1dcb0693` (news success semantics), `8004fb29` (notification timing validation), `642cfa01` (provider heartbeat configuration), `112b219e` (provider tests), `4b6858d3` (worker hardening tests).
- Current code head: `4b6858d3b2acacff4140a47c1167a426a0937156`.
- At the time of this update, GitHub has not exposed a CI workflow run or commit status for this exact head. These changes are committed but must not be described as CI-validated until the full pipeline runs and passes.
- No live provider test, production deployment, hosted worker continuity, push delivery, Lovable UI modification, merge, or REAL/order enablement was performed.


## Follow-up continuation — 28 November 2026

### CI regression correction
- The full-suite run [46157811935](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46157811935) exposed three legacy notification-worker tests that intentionally use 10–50 ms polling intervals. The new lower bound of 100 ms rejected those supported test/runtime intervals; 2,541 tests and 44 subtests passed, with exactly these three failures.
- Restored compatibility by setting the finite notification polling interval range to 0.01–3600 seconds. Invalid values still reject booleans, NaN, infinity, zero, values below 0.01 and values above 3600. The stop timeout remains finite and bounded at 0–60 seconds.
- Updated the hardening regression test to reject 0.001 seconds rather than 0.01 seconds. The fix is committed; it is not marked CI-passed until the new workflow run completes.

### News evidence independence
- Added a trusted `publisher_group` field to `NewsSourcePolicy`. Feed IDs and hostnames alone do not establish independent editorial sources; the host can now group syndication aliases and related feeds under one publisher identity.
- Cross-publisher review candidates are now created only when the two configured source policies belong to different publisher groups. If a prior source is no longer in the trusted policy set, it is not treated as corroboration.
- Added a regression test proving that two feed IDs from the same configured publisher group do not count as independent corroboration.
- This remains headline-level candidate matching, not article verification or proof of independent reporting. Full article retrieval, factual claim extraction, contradiction analysis and provenance-aware source lineage remain open.

### Validation status
- New commits after the previous ledger update: notification interval compatibility fix, test adjustment, publisher-group corroboration guard and regression test.
- Full CI has not yet reported a result for the latest branch tip. Do not mark these changes as validated until the complete workflow passes.
- No live broker session, hosted worker, shared production database, KMS, real push delivery, Lovable acceptance, merge or deployment was performed. SIMULAÇÃO remains the only enabled mode; REAL, order submission and money movement remain disabled.


### CI completion confirmation — 28 November 2026
- The corrected head `613a9c06bee085fe4c4bf2105665c8c906e2af4c` completed GitHub Actions run [46159301464](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46159301464) with conclusion SUCCESS.
- Confirmed successful steps: P1.9 robustness tests, full test suite, dependency security audit, Python surface compilation, production container build and health smoke test, standalone analyst container build and health smoke test, Windows PowerShell validation, protected-branch compatibility check, and required commit-status publication.
- This supersedes the earlier statement that CI was still pending for this head. It validates repository tests/builds only; it does not replace live-provider, production infrastructure, hosted-worker, push-device, or Lovable end-to-end acceptance.


### RSS transport SSRF hardening — 28 November 2026
- The default RSS/Atom HTTP transport now resolves each configured publisher hostname, rejects empty, invalid, private, loopback, link-local, reserved, or mixed public/private DNS answer sets, and connects to one of the validated public IPs without performing a second DNS lookup in the HTTPS connection.
- TLS certificate validation and SNI continue to use the original configured hostname while the TCP socket is pinned to the validated IP. Redirects remain rejected; response size, status, content length, timeout and HTTPS port remain bounded.
- Added tests for public IPv4/IPv6 answers, duplicate address normalization, private/mixed DNS rejection, DNS failures, and verifying that the TCP connection uses the pinned IP while TLS uses the original hostname.
- The injectable opener remains a test seam; production default transport uses the pinned HTTPS implementation. This does not provide article-body retrieval, publisher fact verification, or Web Push sender DNS pinning.
- Latest code changes require the full CI workflow to pass before this hardening is marked validated.


### Confirmed CI and calendar-worker lifecycle hardening — 28 November 2026
- GitHub Actions run [46159719444](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46159719444), run 8803, completed with overall SUCCESS on head `80d5f9b6ff6e24f780d53bcd008413ef37b95485`. All jobs passed: P1.9 robustness, full test suite, dependency audit, Python compilation, production and analyst container builds/health smoke tests, Windows PowerShell validation, protected-branch compatibility, and required status publication.
- Added finite/bounded shutdown-timeout validation to `EconomicCalendarPollingWorker.stop()`, aligned with the notification worker lifecycle contract. Invalid bool/NaN/infinity/negative/over-60s values now fail explicitly; zero timeout remains valid. Added parameterized regression coverage.
- The calendar-worker change and its tests were committed after run 8803; therefore they require a fresh CI run on the exact new head and are not yet marked validated.
- Calendar date-only event precision remains an explicit foundation gap: the current normalizer requires a timezone-aware scheduled timestamp. It must not fabricate midnight for official sources that publish only a date. The schema/API migration is not silently considered complete.


### Economic calendar date-only precision — 28 November 2026
- Added explicit `CalendarTimePrecision.EXACT` and `DATE_ONLY` semantics. A date-only official event stores `scheduled_date` and a null `scheduled_at`; the normalizer rejects timestamp-shaped date-only values and never fabricates midnight.
- Preserved existing exact timestamp behavior and timezone normalization.
- Extended the local SQLite observation schema with `scheduled_date`, including an additive migration for existing databases. Date-only observations can be queried by their calendar date; exact events remain filtered by their timestamp.
- Added normalization, persistence, and legacy-schema migration regression tests.
- CI runs for intermediate commits show the targeted robustness tests and/or full suite passing, but this ledger entry is NOT considered validated until the full CI run for the final branch head completes successfully.
- Limitation remains: date-only filtering uses the calendar-date portion of the requested UTC range. Provider-specific local calendar zones and official calendar adapters still need explicit configuration and validation before production use.


### cTrader standalone provider registration seam — 28 November 2026
- The standalone market-data provider factory now accepts an explicit host-injected `ctrader_adapter_factory` for the existing `CTraderReadOnlyMarketDataAdapter`. The `ctrader_demo` provider cannot be selected without that trusted factory; it does not create credentials, OAuth clients, transports, or pretend a connection is active.
- Added tests for fail-closed behavior without the host factory and type-checked adapter registration when the host supplies it.
- This is a registration seam only. The production OAuth/KMS configuration, official Open API transport, DEMO account handshake, provider session validation, and live candle/quote tests remain separate release gates.
- CI for the provider-factory commit is running; no pass is claimed until the exact final head completes.


### CI confirmation — cTrader provider registration seam (28 November 2026)
- GitHub Actions run [46160647350](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46160647350) completed with overall SUCCESS on code head `593af4f4fa00846afa11b0ba4972ade5d5cc995d`.
- All four workflow jobs passed: P1.9 robustness tests (17 passed), full test suite (2,567 passed and 44 subtests passed), dependency security audit, Python compilation, production and analyst container builds/health checks, Windows PowerShell validation, protected-branch compatibility and required commit-status publication.
- This validates the date-only economic-calendar precision work, worker lifecycle hardening, RSS pinned-transport hardening, cTrader provider-factory seam and associated regression tests present in that code head. It does not validate a real cTrader OAuth login, DEMO account handshake, live quotes/candles, official calendar publisher adapters, hosted scheduling, shared PostgreSQL/KMS, Web Push closed-app delivery, or Lovable end-to-end wiring.
- PR #534 remains open, draft and unmerged. No deployment, frontend modification, REAL activation, order submission or money movement was performed.


### cTrader application-dispatcher visibility — review correction (28 November 2026)
- The previous review correctly observed that `StandaloneRuntime` does not pass its tenant provider registries/account services into `build_standalone_application`; the six-area dispatcher's generic Central handler therefore does not itself render owner-scoped provider sessions.
- That observation was incorrectly described as a missing HTTP integration. Inspection of `standalone_app.py` confirms dedicated tenant-scoped HTTP endpoints already exist for cTrader OAuth provisioning/callback, DEMO account listing and selection, provider connection status, session health, reconnect, and disconnect/revocation. These routes resolve `TenantContext` from the trusted WSGI identity boundary rather than accepting tenant IDs from browser payloads.
- Accordingly, this is a separation between the six-area generic dispatcher and the dedicated provider API, not proof that the cTrader API routes are absent. Do not add duplicate routes or pass raw tenant identifiers through the area dispatcher. The remaining question is whether the standalone host actually injects the OAuth/KMS/transport dependencies required to activate those routes in a deployment.


### Standalone container and production entrypoints — review correction (28 November 2026)
- The previous review inspected only the root `Dockerfile` and `app.py` and incorrectly concluded that the independent standalone service lacked its own container entrypoint.
- The repository also contains `Dockerfile.standalone`, whose command is `python standalone_app.py`. The CI workflow explicitly builds this image and runs its health smoke test with `CONTROLADOR_SINGLE_USER_IDENTITY=ci-owner`; `standalone_app.py` constructs `StandaloneRuntime`, serves `StandaloneWSGIApplication`, and closes the runtime on shutdown.
- The root `Dockerfile` and `app.py` remain the legacy operational service. They are a separate image/entrypoint and must not be confused with the standalone analyst container.
- Therefore, the existence and basic startup of the standalone container ARE covered by CI. The remaining release gates are real host dependency injection, remote identity middleware, production deployment/provisioning, live provider sessions, persistent shared infrastructure and external end-to-end acceptance. No entrypoint replacement is needed based on this finding.


### Standalone host dependency activation — review correction (28 November 2026)
- The standalone host bootstrap contract is already implemented in `standalone_app.py` through the operator-controlled `CONTROLADOR_STANDALONE_RUNTIME_FACTORY=module:function` setting. The configured module is imported only during server startup; request payloads cannot select or alter the factory.
- The bootstrap validates the module/function syntax, requires a callable factory, wraps import/factory failures without silently falling back, and accepts only an active `StandaloneRuntime`. Invalid return values are closed when possible and startup is aborted.
- `tests/test_standalone_app.py` covers default startup when no factory is configured, successful loading of an injected trusted factory, malformed factory specification, invalid return type, and runtime cleanup when application/server startup fails.
- This resolves the previously listed missing-bootstrap implementation item. It does NOT provision any real credentials, KMS, provider transport, notification sink, calendar/news source adapter, hosted worker, or shared database. The operator must still deploy a trusted module that injects those dependencies from secret management and trusted configuration. The default container remains intentionally fail-closed/unconfigured for optional integrations; health checks do not prove live provider or push delivery.


### CI confirmation — security-mode correction (28 November 2026)
- GitHub Actions run [46163779461](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46163779461) completed with conclusion SUCCESS for commit `7c8ba480195b3880df0660f75bafafb03623bbb6`.
- This validates the repository workflow for the REAL-mode authorization correction and its current branch contents. It does not prove live broker connections, production secrets/KMS, hosted worker continuity, external push delivery, or Lovable end-to-end acceptance.


### News evidence integration hardening — 28 November 2026
- Fixed the production source-identity seam: the polling worker now asks the trusted corroborator to resolve an article URL to exactly one configured source_id policy, rather than passing the URL hostname as if it were the policy identifier. Unknown or ambiguous publisher mappings fail closed; test doubles without the resolver retain their generic host-key behavior.
- Exposed the corroborator's configured persistence adapter through a read-only store property. This allows StandaloneRuntime's existing tenant/subject and backup-path checks to actually inspect the injected news evidence store; previously the runtime looked for store while the correlator only held _store, silently skipping those boundary checks.
- Added regression coverage for publisher resolution, ambiguous/unknown domains, worker use of configured publisher IDs, and runtime-visible store identity. GitHub Actions for the latest branch head are pending; these changes are not marked validated until CI completes.

## Selective intelligence reuse — 28 November 2026
- [x] Review OpenTerminalUI's research-autopilot and multi-agent-debate patterns against existing Controlador-trade capabilities. Multi-agent debate is not copied because `IntegratedMarketReader` and `SeniorMarketReasoner` already preserve independent domains, supporting/contradicting evidence, conflicts and reassessment; a second orchestrator would duplicate logic and introduce LLM cost/provider requirements.
- [x] Add an independent Python-standard-library strategy robustness scorecard inspired by OpenTerminalUI's MIT-licensed research-validation approach: untouched out-of-sample-only input, at least 30 completed trades and 60 periods, explicit costs-included flag, aligned benchmark, second run with declared >=2x costs, trial-count correction (PSR/DSR), moving-block bootstrap and rolling-window stability. Degenerate variance abstains instead of manufacturing confidence. `analysis/strategy_robustness.py`; regression tests in `analysis/test_strategy_robustness.py`.
- [ ] CI validation is pending for the new robustness implementation. It is not yet wired into a live backtest/Estudo API, and no strategy can be promoted by this scorecard. `ROBUST_REQUIRES_REVIEW` is diagnostic only, not a profitability probability or execution authorization.
- [x] Review OpenTraderWorld FSL-1.1-MIT terms. No code copied because the current license restricts competing commercial use; only independently implemented engineering principles may be adopted. See `docs/INTELLIGENCE_REUSE_REVIEW.md`.

## Statistical formula correction — 28 November 2026
- [x] Correct the PSR denominator to use the non-excess kurtosis convention required by Bailey–López de Prado; the implementation stores excess kurtosis and converts it explicitly in the formula.
- [x] Correct DSR trial correction to use cross-sectional variance of the selection-period Sharpe ratios for every strategy trial, rather than reusing the selected strategy's time-series Sharpe-estimation variance. The API now requires exactly one finite selection-period Sharpe per declared trial and abstains when the trial record is incomplete.
- [x] Add regression tests for Gaussian-kurtosis convention, DSR trial-dispersion calculation, missing/incomplete trial records and trial-count consistency.
- [ ] Re-run CI after the formula correction and integrate the scorecard with a real backtest trial ledger. The selection-period trial Sharpe inputs must be retained by the backtest engine; never reconstruct or invent discarded trials.

## CSCV backtest-overfitting diagnostic — 28 November 2026
- [x] Add an independent standard-library CSCV/PBO diagnostic over a chronological period-by-strategy return matrix. It evaluates all half-block combinations for 8–16 even contiguous blocks, reports PBO, selected-winner out-of-sample loss frequency, OOS Sharpe summaries and selection frequency. Zero-variance strategies receive a conservative zero Sharpe; invalid/ragged matrices are rejected.
- [x] Add regression tests for combinatorial split counts, tie behavior, selection-frequency accounting, invalid matrices and unsupported block counts.
- [ ] Integrate only after the backtest engine records every attempted strategy variant and its full time-aligned return series, preserves chronological holdout, and records actual transaction costs. The current backtest engine does not yet provide that evidence; PBO remains an isolated diagnostic and must not be presented as a live feature.

## Selection-versus-holdout separation — 28 November 2026
- [x] Separate the selection-period return sample from the untouched out-of-sample holdout. DSR is now computed only from the selected variant's selection-period returns and the cross-sectional Sharpe ratios of all recorded variants; PSR, bootstrap and rolling stability use the distinct OOS sample and aligned benchmark.
- [x] Require the selected variant index to be the selection-period Sharpe winner and verify its supplied trial Sharpe matches the selected returns at the same unannualized frequency. Missing, inconsistent or insufficient selection records fail closed.
- [ ] The current backtest engine does not yet produce separate immutable selection/holdout datasets or retain every trial's same-window Sharpe. Do not call the robustness workflow complete until this data lineage and cost model are integrated.

## Effective-trial correction and bounded CSCV — 28 November 2026
- [x] Separate recorded strategy variants from the effective number of independent trials used by DSR. The caller must supply `effective_num_trials` from a defensible correlation-aware estimate, bounded by the recorded trial count; the scorecard no longer silently assumes every parameter variant is independent.
- [x] Optimize CSCV by pre-aggregating centered block moments, reducing per-split work to block/strategy aggregates rather than rescanning every period. Bound the input matrix to 2,000,000 cells and retain exact combinatorial split accounting.
- [ ] Validate effective-trial estimation against the actual backtest search space; until then DSR must be presented with its independence assumption and uncertainty, not as a calibrated probability.

## Strategy robustness CI confirmation and integration boundary — 28 November 2026
- [x] GitHub Actions run [46167329702](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46167329702) completed SUCCESS for code head `b8d7046943287cedb1b424f9c0b93f3fd34ae599`; run [46167303712](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46167303712) also completed SUCCESS for the preceding CSCV precision correction.
- [x] The latest tested head includes the CSCV out-of-sample mean precision correction and bounded-memory aggregation optimization in `analysis/strategy_robustness.py`.
- [ ] The robustness diagnostics remain research components, not a live Estudo feature. The current `BacktestEngine` emits individual backtest results but does not persist every attempted parameter/strategy variant as a complete, time-aligned return matrix, nor immutable selection/holdout partitions and trial-count provenance. Do not claim an integrated anti-overfitting workflow until that data contract, durable tenant-scoped trial ledger, API exposure and Estudo consumption are implemented and tested.
- [ ] Effective-trial count is still supplied by the caller; correlation-aware estimation from the recorded strategy search space is not yet implemented. Keep the DSR limitation visible.
- [ ] No production database, real provider feed, live backtest execution, or Lovable end-to-end test is implied by CI success. PR #534 remains draft/open/unmerged; no deployment or REAL execution authorization.



## Trusted global news source bootstrap — 28 Nov 2026

- Added `integration/news_source_configuration.py` to build the news evidence correlator from explicit host-controlled `CONTROLADOR_NEWS_SOURCE_POLICIES` JSON. Publisher identity and trust tier are never accepted from RSS payloads.
- Wired this builder into `StandaloneRuntime` when a trusted correlator was not injected. When configured, the runtime creates/initializes the owner-scoped `news-evidence.sqlite3` store inside the runtime backup directory; the existing RSS polling worker can then start when feed URLs are configured too.
- Rejects malformed policy JSON, unsupported fields/tiers, duplicate source IDs, duplicate hosts and overlapping parent/subdomain trust scopes. Missing policy keeps evidence polling disabled; no implicit trust fallback.
- Added regression tests for disabled-by-default behavior, owner-scoped persistence, trusted host resolution and malformed/ambiguous policy rejection.
- Added `docs/NEWS_SOURCE_CONFIGURATION.md` with configuration schema, starter official Federal Reserve/ECB feed URLs, polling limits, source-trust rules and explicit limitations.
- Latest implementation commits: `292254c1` (builder), `abe79e15` (runtime wiring), `618f6df5` (tests), `1ff8e7c9` (overlap rejection), `0711fb33` (configuration guide).
- At ledger update time GitHub had not yet exposed a workflow run or commit status for exact latest head `0711fb3319c5312df66263c80221c8f331026c05`; this increment is **not yet CI-validated**.
- This does not mean news is live by default: operators must configure approved RSS feed URLs and the matching trusted publisher policies. Current ingestion remains headline-level; full-article retrieval/claim extraction, official global calendar adapters, hosted worker continuity, shared production DB/KMS and Lovable end-to-end acceptance remain open. No live feed, real device or hosted deployment was tested.


## News polling-to-application read path — 28 Nov 2026

- `NewsPollingWorker` now retains the last provider batch in memory and exposes it through `latest_items()`; reading news in the app does not trigger another RSS network poll when the standalone worker is attached.
- `StandaloneRuntime` attaches its worker to `EcosystemService` after startup. The Analysis/news handler reads the worker's cached batch and the corroborator's already-persisted evidence records.
- Removed evidence ingestion side effects from `EcosystemService.news_status()`. The background worker is the sole ingestion path; the API no longer attempts to identify a publisher by raw hostname or writes evidence during a user read.
- Added symbol matching against exact tickers, currency-pair components and headline-classified asset aliases (including XAU/GOLD and XAG/SILVER).
- Response now exposes worker collection state, persisted evidence, and explicit item freshness (`CURRENT`, `STALE`, `NO_DATA`). Partial collection is not reported as live.
- Added tests for worker cache exposure, API reads without another provider fetch, persisted evidence reads without duplicate ingestion, and partial collection freshness.
- Latest implementation commits: `746cfaa3`, `36814182`, `3bffba48`, `93536576`, `1e574324`, `a630682d`, `fe7cde79`, `051f6752`.
- CI status for this new increment has not yet been returned by GitHub; it is **not marked CI-validated**.
- The cache is process-local and represents the most recent bounded poll batch, not a durable complete news archive. The evidence store remains SQLite/single-runtime; hosted continuous collection, cross-replica shared storage, full article retrieval/claim extraction and live external feed acceptance remain release gates.


## High-impact news notifications — 28 Nov 2026

- Added an optional evidence callback to `NewsPollingWorker`. It runs only after a new evidence record is persisted, only when the conservative headline classifier returns `HIGH_REVIEW`, and never for duplicate evidence.
- Standalone runtime routes these alerts through the trusted local `TenantNotificationDispatcher`, with a deterministic notification ID derived from the evidence ID. The alert says the headline is unverified and is not a price forecast or trading instruction.
- Notification callback errors are counted separately from feed/evidence ingestion errors; a failed notification does not rewrite a successfully persisted evidence cycle as an ingestion failure.
- Worker now treats partial feed coverage as `PARTIAL`, not healthy. A successful response from only some configured feeds no longer advances the full-cycle success timestamp.
- Added tests for high-impact alert emission, duplicate/low-impact suppression, notification error isolation and partial feed coverage.
- Latest commits: `078f16ba`, `0ee2c0d7`, `f4c95b11`, `f48c1f5b`, `35a19bbf`, `59fd9aed`.
- GitHub CI has not yet returned workflow runs or status checks for this increment; these changes remain **not CI-validated**. External push delivery and mobile/browser receipt are also untested.
- Alerts are deliberately limited to `HIGH_REVIEW` headline triage to avoid flooding. They are not a confirmation of facts or a trade signal. User preferences, per-asset subscriptions and hosted multi-replica delivery remain separate work.


## News alert and evidence-memory hardening — 28 Nov 2026

- News alerting is now connected to the tenant-scoped notification dispatcher. Only newly persisted `HIGH_REVIEW` headline evidence can trigger an `IMPORTANT` market notification; evidence IDs make the notification deterministic, and duplicate/lower-review headlines are suppressed.
- Notification callback failures are reported separately from evidence ingestion state.
- Worker health now accounts for configured-feed coverage. A partial response from a multi-feed configuration remains `PARTIAL` and does not advance the full-success timestamp.
- Active evidence matching now loads only the most recent 72 hours and at most 5,000 records into memory. Older published headlines remain in the append-only tenant SQLite audit store but do not participate in recent corroboration or inflate the active matching set.
- Added regression coverage for high-impact alert gating, deduplication, callback error isolation, partial feed coverage, bounded evidence loading and stale headline exclusion from active memory.
- Latest commits: `b42e1b4f`, `dd2b1efd`, `cfa04b52`, `41639b51` (plus alert/coverage commits `078f16ba`, `0ee2c0d7`, `f4c95b11`, `f48c1f5b`, `35a19bbf`, `59fd9aed`).
- CI is still not confirmed for the final head. The earlier CI run was observed in progress before the latest hardening commits; no success is claimed for the current head.
- Disk retention/compaction for the append-only SQLite archive, shared production database, hosted worker continuity, full article analysis, source/calendar coverage and live browser/push delivery remain incomplete.


## News collection, app read path and owner alerts — 28 Nov 2026

- Added trusted publisher-policy bootstrap from `CONTROLADOR_NEWS_SOURCE_POLICIES`; source identity and tier are host-controlled, with overlapping/ambiguous host scopes rejected. RSS feed URLs and publisher trust remain separate configuration controls.
- Wired the trusted evidence store into StandaloneRuntime. The background poller owns collection; the Analysis/news read path consumes its cached batch and persisted evidence instead of polling the feeds again on every request. Managed runtime does not fall back to request-time HTTP polling when its worker is absent.
- Preserved direct non-managed EcosystemService compatibility for tests/adapters, but it resolves each article URL through the explicit trusted source policy before ingestion; unknown publishers become partial evidence errors rather than implicit trusted sources.
- Worker reports cache freshness, successful/partial/unavailable state and configured-feed coverage. Partial feed reachability is not called fully live.
- New high-review headlines can create deterministic owner-scoped alerts only for `OFFICIAL_PRIMARY` and `TRUSTED_MEDIA` sources. Commentary, duplicates and lower-review headlines do not alert. Alerts are written to the tenant inbox/outbox and the existing local single-user notification center consumed by the app/API. Notification failures are isolated from evidence-ingestion status.
- Active matching memory is bounded to 72 hours and 5,000 records. Older published headlines remain in the append-only SQLite audit store but do not participate in recent corroboration. Disk retention/compaction is still open.
- Added `docs/NEWS_SOURCE_CONFIGURATION.md` and `docs/NEWS_SOURCE_CATALOG.md`. The catalogue lists official starter feeds and official feed directories for the Federal Reserve, ECB, BLS, SEC, Bank of Japan, Bank of Canada and BCB. The feed endpoints have not been live-tested from the deployed runtime; source acceptance still requires deployed health/freshness checks.
- Added regression coverage for trusted source configuration, cached reads, no request-time polling in managed runtime, owner-scoped evidence, high-impact alert gating, duplicate suppression, commentary suppression, notification error isolation, partial feed coverage and bounded recent evidence loading.
- Code head `aabf60b9e6e7261a9c429886d7be4683fb1968cc`: CI run [46169604443](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46169604443) has passed P1.9, full test suite, dependency security audit, Python compilation, production container build and production health smoke; standalone analyst container build was still running at ledger update time, so the overall workflow is not yet marked passed. Windows PowerShell validation passed.
- Catalogue documentation commit: `3bdc68885eeaa32f62dc75073ce717413ba1a7f3`. This ledger update is documentation-only.
- Still open: full-article retrieval and claim/contradiction extraction; broad journalism feed validation and economic-calendar adapters; source freshness tests in deployed hosting; shared production database/KMS and multi-replica worker; browser/mobile closed-app push acceptance; real MT5/cTrader market feed validation; and Lovable screen-by-screen API acceptance. No Lovable UI was changed, no EA/FOMO added, no order execution or money movement enabled, and no PR merge/deployment performed.


### Final CI result for the news integration code head

- CI run [46169604443](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46169604443) completed successfully on code head `aabf60b9e6e7261a9c429886d7be4683fb1968cc`.
- All four jobs passed: main CI (P1.9 robustness tests, full suite, dependency audit, Python compilation, production container build/health smoke and standalone analyst container build/health smoke), Windows PowerShell validation, protected-branch compatibility, and required commit-status publication.
- The curated source catalogue and subsequent completion-ledger updates are documentation-only commits on top of the tested code head; no application code changed after the successful run.
- This CI pass does not constitute live RSS feed acceptance, hosted worker continuity, multi-replica production storage, full-article verification, real broker market-data validation, push delivery with the app closed, or Lovable end-to-end acceptance.


## Registered strategy replay — 28 November 2026

- Added a research-only replay adapter for the existing in-repository `StrategyPipeline`, with explicit version `technical-pipeline-v1` and a 30-closed-candle warm-up. Each historical decision is generated from the current candle and prior history only; unknown strategy versions are rejected.
- Exposed `evaluate_registered_strategy_trial` through the existing Estudo handler, using the server-injected tenant/subject context and the existing append-only strategy trial ledger. The request cannot override tenant identity.
- Added integration tests for registered strategy dispatch, generated-decision provenance, tenant isolation, and rejection of unregistered strategy versions.
- This closes the earlier gap where the only historical evaluator accepted caller-supplied decisions, but it does **not** complete robust strategy recommendation: candles are still caller-supplied rather than fetched from immutable provider snapshots; the backtest remains gross of spread/commission/slippage; strategy variants/trial returns are not fully captured; and `evaluate_strategy_robustness`/CSCV/DSR are not yet wired into the Estudo promotion workflow.
- Research replay is diagnostic only: `promotion_allowed=false`, `execution_authorized=false`, and no orders are submitted. No probability-of-profit claim is made.
- Commits: `7dcebb39` (registered replay adapter), `a499ee58` (Estudo API wiring), `37c9f112` (integration tests).
- GitHub has not yet reported a workflow run for exact latest test commit `37c9f112be5d2c24691e4faa2f1d4e08acb3d34b`; this increment is **not yet CI-validated**.


## CI failure diagnosis and compatibility correction — 28 November 2026

- CI run [46180914941](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46180914941) failed the full suite with 1 failure, 2,642 passed and 44 subtests passed. The failure was not in the newly added registered-strategy replay: an existing news-classification test expected the legacy limitation key `full_article_not_verified`, while the current classifier emitted the newer equivalent `not_verified_against_full_article`.
- Restored the legacy audit key as an additional backward-compatible limitation while retaining the more explicit current key. No classification behavior or trust level was weakened.
- Correction commit: `1b472d1a03b87dc1226ca4e2d6a6de4c5f13f358`.
- GitHub had not yet exposed a workflow run for the correction commit at the time of this ledger update. The corrected code is therefore **not yet CI-validated**. Do not treat the prior failed run as a pass or the correction as validated until a fresh full run succeeds.


## Auditoria retroativa da fundação — 28 de novembro de 2026

- Criado docs/FOUNDATION_RETROACTIVE_AUDIT.md para recuperar pendências anteriores e impedir perda de trabalho entre o Project Master Specification, addenda, planos, testes, status de conclusão e PRs.
- Descoberta: o master spec dizia que P53 era o último marco confirmado, mas o repositório contém addenda/planos P54–P127 e o status de conclusão declara artefatos P128–P149. O master spec foi corrigido para apontar os artefatos recuperados, sem inventar conteúdo de marcos ausentes.
- P54–P110: addenda e famílias de módulos/testes localizadas para validação de hipóteses, conhecimento confiável, memória, auditoria, laboratório, adaptação, governança, uso controlado, feedback e validação.
- P111–P119: addendum de pré-REAL/liberação controlada localizado. Contratos de autorização não constituem autorização operacional.
- P120–P127: planos individuais recuperados para resultado, reconciliação externa, dados de mercado, ordem, sessão, sandbox/DEMO, segurança pré-REAL e integração IC Markets MT5 DEMO.
- P128–P149: PROJECT_COMPLETION_STATUS.md declara essa faixa; arquivos P128, P138 e P139 foram localizados. A auditoria individual de todos os artefatos e da integração runtime/API permanece aberta.
- P1–P22: a recuperação individual continua pendente; o master spec mantém os artefatos históricos como fonte de verdade e proíbe reconstrução por suposição.
- Contradição de autorização REAL corrigida em docs/STANDALONE_COMPLETION_ROADMAP.md: a abertura agora mantém SIMULAÇÃO como modo ativo e REAL/ordens/movimentação financeira desabilitados nesta fundação. P111–P119 e P120–P126 são contratos históricos de segurança, não ativação atual.
- Evidência de round-trip MT5 DEMO em PROJECT_COMPLETION_STATUS.md (01/10/2026) permanece evidência histórica daquele ambiente; não comprova conexão do novo aplicativo standalone hospedado.
- O relatório inclui pendências transversais antigas: snapshots imutáveis de provider no Estudo, custos reais de backtest, trials/retornos completos para DSR/CSCV, calendário oficial, artigo integral e conflitos de notícias, vídeo-análise ponta a ponta, contexto cross-market, síntese adversarial, persistência/identidade/KMS, workers hospedados, push com app fechado, Reserva Fiscal, Assistente read-only e aceitação tela a tela do Lovable.
- GitHub Actions run 46181167812 passou nos quatro jobs para o head anterior 11c5ccddb4fa39a88dedff0464e3b55cc8865e20: CI completo, validação Windows PowerShell, compatibilidade da branch protegida e publicação dos status obrigatórios.
- As alterações desta auditoria são documentação. O PR #534 continua draft, aberto e não mesclado; sem deploy, sem alteração do Lovable, sem REAL, sem envio de ordens e sem movimentação de dinheiro.
- Estado: auditoria documental inicial registrada; P1–P22 e P128–P149 precisam de recuperação/verificação individual, e P54–P127 precisam de aceitação integrada, não apenas presença de código/testes.


### P128/P138/P139 standalone composition audit — 28 November 2026

- Confirmed P128/P138/P139 artifacts and unit/integration tests exist. P139 is composed inside ControlledAutomationService.post_demo_learning; EcosystemService creates that legacy service, but the standalone area factory does not expose or invoke the post-demo learning path.
- The standalone LearningStateStore persists educational sources/resources/observations/activities/attempts, not OperationLearningNote, OperationLearningHandoff or reconciled P50/P51/P52 operational evidence. OperationLearningJournal is in-memory by default.
- This is an integration/persistence gap, not a reason to duplicate the P128–P139 domain logic. The remaining work is a tenant-scoped append-only operational learning store, trusted outcome source, durable provenance, idempotency, backup/restore, read-only Study API and tests proving no unverified outcome enters learning.
- The gap and evidence are documented in docs/FOUNDATION_RETROACTIVE_AUDIT.md and PROJECT_COMPLETION_STATUS.md. Do not expose the legacy app.py learning endpoints as proof of standalone integration.
- No new runtime behavior was changed in this audit. No false learning, fake outcomes or untrusted client-supplied outcomes were added.


## Immutable market snapshot primitive — 28 Nov 2026

- Added `analysis/tenant_market_snapshot_store.py`: tenant/subject-scoped SQLite storage for complete normalized broker snapshots, including source connection ID, canonical symbol/timeframe, provider-reported receive time, candle range/count, canonical payload and SHA-256 checksum.
- Snapshot IDs are immutable: identical retries are idempotent; reuse with changed source or payload is rejected. Reads re-compute and verify the payload checksum. Queries are tenant/subject scoped.
- Added regression tests for persistence/checksum, idempotency and conflict rejection, tenant isolation, chronology validation and tamper detection.
- Important boundary: the store records a snapshot passed by the server-side provider boundary. Its provenance is explicitly labeled `PROVIDER_BOUNDARY_ASSERTED_NOT_INDEPENDENTLY_VERIFIED`; this is not proof of broker authenticity, candle closure, provider liveness, or clock synchronization.
- This is a **new foundation primitive only**. It is not yet instantiated by `StandaloneRuntime`, connected to the analysis/replay path, or included in the runtime backup/readiness inventory. Do not treat provider snapshot capture or Estudo replay as end-to-end complete until those integrations and tests are done.
- Latest commits: `ac8ab525` (store), `d5fe74b2` (tests), `aabe15b8` (timeframe canonicalization and bounded snapshot size). No workflow run or commit status was visible for the new head at the time of this update; CI validation is pending.


## Provider snapshot capture wired into standalone analysis — 28 Nov 2026

- Integrated `TenantMarketSnapshotStore` into `StandaloneRuntime`, sharing the already-backed-up and readiness-inventoried `tenant-signal-evidence.sqlite3` database. No new SQLite file or backup allowlist entry is required.
- The primary selected provider analyzer and tenant/account analyzer factory now receive the snapshot persistence callback. Each analysis request carries the authenticated tenant context from the standalone route or the tenant connection monitor.
- `StandaloneMarketAnalysisService` now constructs the normalized `BrokerMarketDataSnapshot` from the actual market-data result and persists it only when the provider is in the explicit read-only market-data allowlist and a trusted `TenantContext` is present. The response includes a snapshot audit status/ID result.
- The deterministic snapshot ID is scoped by source/account, symbol, timeframe, provider receive time, last candle time and candle count. A conflicting payload under the same ID is rejected by the immutable store rather than silently overwritten.
- This now connects provider analysis to durable snapshot capture for configured/allowlisted provider paths. It still does **not** establish broker authenticity, independently verify candles, prove candle-close/session correctness beyond existing runtime gates, or prove a live provider handshake in the hosted deployment.
- Estudo replay is not yet switched to load these persisted snapshots; that is the next integration. A dedicated end-to-end test covering analysis → snapshot persistence → retrieval → replay remains required.
- Commits: `a39f4588` (analysis capture), `21c6c913` (runtime store wiring), `e87a50b3` (trusted context through analysis route), `bd24dccf` (runtime context binding). A fresh full CI run on the exact latest head is required; no test result is claimed here.


## Estudo replay bound to persisted market snapshots — 28 Nov 2026

- Added the Study operation `evaluate_registered_snapshot_trial`. It retrieves a snapshot through the trusted runtime-owned store and tenant context; the request cannot supply or override the candle payload.
- The replay uses the repository's registered `technical-pipeline-v1`, keeps the existing selection/holdout ledger, and binds `dataset_id` to the immutable `snapshot_id`. Snapshots with fewer than 30 candles return `INSUFFICIENT_SNAPSHOT_HISTORY`.
- The result records snapshot ID, source connection ID, symbol, timeframe, payload SHA-256 and the explicit provenance boundary. The existing research-only behavior remains: no strategy promotion, no order execution and no money movement.
- Updated snapshot identity to fingerprint the complete OHLCV candle sequence, so corrected data creates a distinct snapshot identity rather than colliding merely because timestamps and candle counts match.
- This closes the basic data path from an allowlisted provider analysis into persisted snapshots and then Study replay. It does not yet add a cost-aware net-return engine, independent provider reconciliation, full strategy-trial matrix/DSR-CSCV gate, or end-to-end automated acceptance covering provider capture → snapshot persistence → replay.
- Commits: `aebd09a1` (Study replay operation), `c5c13433` (runtime injection), `092db639` (full OHLCV fingerprint). The exact head still requires full CI; no validation pass is claimed.


- Added regression coverage for provider snapshot capture from `StandaloneMarketAnalysisService`: allowlisted provider + trusted tenant context persists; untrusted provider context does not persist.
- Added an integration test that creates a tenant-scoped persisted snapshot, invokes the Study registered-snapshot replay operation, and verifies the result carries snapshot/source provenance while keeping promotion and execution disabled.
- These tests are committed in `55fa0a8b` and `2eccc587`; execution by GitHub Actions is still pending and must not be represented as passed until the exact head reports a successful run.


- Snapshot persistence errors are now returned explicitly as `PERSISTENCE_ERROR` with an error class, rather than falsely reporting a save or aborting the entire market-analysis response. Added a regression test for this fail-soft behavior. A signal response without a persisted snapshot remains distinguishable and cannot be replayed from the snapshot store.
- Commits: `d1437943` (fail-soft audit status), `c8a7f512` (regression test). Exact-head CI remains pending.


## Explicit transaction-cost accounting primitive — 28 Nov 2026

- Added `analysis/execution_costs.py` and regression tests for an explicit per-trade cost breakdown: spread, commission, slippage, swap, financing and currency conversion.
- The calculator subtracts all six amounts from gross P/L and reports net P/L and net return only when every component is explicitly supplied, finite and non-negative. A verified source identifier, timezone-aware verification timestamp, account currency and positive capital-at-risk basis are required.
- Unknown cost fields are rejected; they are never silently defaulted to zero. The output explicitly records that costs are complete and that execution remains unauthorized.
- Deliberate boundary: amounts must already be converted into the same account currency. This primitive does not infer broker tariffs, convert currencies, estimate fills, or claim that a source is independently authentic. A caller must provide evidence-backed values.
- **Not yet integrated** into historical replay, the strategy robustness evaluator, or the full selection/holdout matrix. Existing backtests therefore remain gross and must not be described as net-of-costs or eligible for robustness promotion.
- Commits: `425a9549` (cost accounting primitive), `5c4dadb0` (tests). Test execution on the exact PR head is pending.


## Recommendation intelligence evidence gate — 28 Nov 2026

- Added `analysis/recommendation_evidence_gate.py` as a fail-closed internal contract for the evidence required before a directional recommendation can be published.
- The gate checks canonical symbol/timeframe, closed candle, provider verification, market-data freshness, versioned strategy, evidence both for and against, explicit risk invalidation, net-cost verification and news-review state.
- Stale/future market timestamps, gross-only or incomplete costs, unchecked/unverified news and missing evidence block directional publication and force `AGUARDAR`.
- It deliberately emits no probability-of-profit or confidence percentage. A directional result is labelled `EVIDENCE_READY_REQUIRES_HUMAN_REVIEW`, not an automatic trading instruction; execution remains unauthorized.
- Added regression tests for complete evidence, stale data, incomplete costs, unverified news, missing counter-evidence and AGUARDAR.
- **Important limitation:** this is a new internal contract and test suite, not yet wired into the live Análise/recommendation response path. Existing signal scores must not be interpreted as calibrated probabilities. It also depends on upstream provider verification, timestamp integrity, news verification and cost-source policy being correctly configured.
- Commits: `da45732a` (gate), `2b44f0e5` (tests). No test pass is claimed until GitHub Actions runs on the exact head.


## Recommendation evidence review wiring — 28 Nov 2026

- Added the evidence gate as an advisory review in the standalone market-analysis response and its existing signal card. The review reports whether a directional recommendation is publishable without replacing or silently changing the existing technical signal.
- Current live-analysis inputs deliberately fail closed: provider identity is not independently verified by this service, closed-candle proof is not yet bound to the review, directional evidence-for/against and risk invalidation are not yet emitted by the strategy pipeline, costs remain gross-only, and news correlation is not yet bound to the same asset/timeframe analysis. The review therefore reports INSUFFICIENT_OR_UNVERIFIED; it does not present a directional recommendation as fully evidenced.
- The freshness budget is now explicit and supplied from the analyzer's timeframe-specific market-data integrity policy, rather than relying on a universal 120-second default.
- Added a standalone integration regression test that checks the review is exposed both at response and signal-card level, remains advisory, lists missing cost/news/evidence blockers, preserves the technical signal, and never authorizes execution.
- Latest code head: 1385f08576eac945f2ea601e9d2633d1a9757468. CI run [46183768857](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46183768857) is queued for this exact head; do not call this increment test-validated until it completes successfully.
- Next integration dependencies: trusted provider registry binding, closed-candle attestation, strategy-generated evidence-for/against and risk invalidation, verified net-cost calculation, and same-cycle news/calendar correlation. Until these exist, the advisory review must remain fail-closed.


## Technical component evidence integration — 28 Nov 2026

- Extended the existing AnalysisResult contract to preserve the six actual StrategyEngine component scores (trend, pressure, structure, rejection, volume and confirmation) and the exact internal AdvancedFilters blockers. No new indicator or synthetic score was introduced.
- The standalone Análise response and its existing signal card now expose `technical_component_evidence`, including the registered `technical-pipeline-v1` strategy identity, raw component values, internal filter blockers and a clear limitation that component scores are not independent confirmation or profit probability.
- The recommendation evidence review now receives directional component evidence only when the final gated signal is directional. Components on the opposing side are recorded as counterevidence; internal filter blockers are also retained. Missing provider attestation, closed-candle proof, risk invalidation, net costs and same-cycle news correlation still keep the review fail-closed.
- Added tests for component-score preservation, exact filter-blocker retention, and API/signal-card exposure without overstating evidence.
- Current code head: `0cc18d9edb83f33511d6a8c2644ae58c82ad5721`. No workflow run was visible for this exact head at ledger update time. The previous exact integration increment passed CI on `1385f08576eac945f2ea601e9d2633d1a9757468` in [run 46183768857](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46183768857); the new component-evidence changes require a fresh full CI run.
- Next: validate all tests on this exact head, then bind trusted provider/session metadata and explicit risk invalidation. Do not use unverified cost inputs or news headlines as proof of a directional recommendation.


## Evidence quality hardening — 28 Nov 2026

- The evidence gate now rejects malformed unhashable signal/cost/news enum values without leaking a TypeError, returns exact `missing_fields`, exposes the freshness budget and provider/candle attestation states, and keeps publication fail-closed.
- Added a mandatory `market_data_integrity_safe` assertion to the publication contract. The standalone analyzer binds it to the actual `MarketDataRuntimeIntegrity` result plus the D1/W1 session-calendar condition; a recent provider receive timestamp alone can no longer satisfy the gate when candle integrity is unsafe.
- Added edge tests for malformed enum payloads, exact missing-field diagnostics and unsafe runtime market-data integrity.
- The technical evidence response continues to label component scores as model components only, not independent confirmation. Provider attestation, candle-close attestation, explicit risk invalidation, verified net costs and same-cycle news/calendar correlation remain unconfigured/unverified in the standalone recommendation path; the gate remains blocked accordingly.
- Latest code head: `2132abe1dd6066b3c7a7e9f71ab49097bab3c0a1`. A fresh workflow result for this exact head was not yet visible at the time of this update. Earlier integration commit `1385f08576eac945f2ea601e9d2633d1a9757468` passed [CI run 46183768857](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46183768857); subsequent component evidence and integrity-hardening changes require their own complete CI pass.


## Candidate invalidation diagnostics — 28 Nov 2026

- The standalone analysis now derives a clearly labeled, unapproved invalidation candidate from the observed recent candle extremes: lowest low of the last up-to-10 candles for a BUY candidate, highest high for a SELL candidate. It records the reference candle timestamp and exact lookback method.
- This value is research context only. It is not copied into the recommendation gate's required `risk_invalidation`, does not become a stop-loss, does not size a position, and cannot authorize an order. Volatility buffers, spread/slippage, broker tick/contract specifications, exposure and account-currency risk are still required before a risk level can be approved.
- Added a regression assertion that the candidate remains distinct from approved risk invalidation.
- Latest code head before this ledger note: `6c4fc6453e43e0187734b6b028fc52e23c019d5e`. The most recent full CI run [46184276456](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46184276456) was started on predecessor `ca73faa58693e49362d7076d1134ab5fe5aa49fc`, not the latest component/integrity/candidate-invalidation changes. Exact latest code requires fresh CI.


- Follow-up edge assertion added: when the runtime market-data integrity flag is false, the evidence gate must emit the specific `MARKET_DATA_INTEGRITY_UNSAFE` blocker as well as the generic missing-evidence blocker. Latest test commit: `fd4f171cb2426f8b7c4c1f6dadc5231b0bc0f35c`; this postdates the CI run on `8c692e1f9264f00a26a814702d7b3186160b5a55` and therefore requires the next exact-head validation.


## Cached news-to-analysis evidence wiring — 28 Nov 2026

- Added an optional cache-only news context provider to `StandaloneMarketAnalysisService`. The existing Análise response and signal card now expose recent source-aware news evidence alongside technical component evidence; no new visible area or UI redesign is introduced.
- StandaloneRuntime injects a callback for both the selected provider analyzer and tenant/account analyzers. The callback refuses ad-hoc provider/network reads: it returns unavailable until the managed poller is marked as owner, then reads only `EcosystemService.news_status` backed by the existing worker cache and owner-scoped evidence store.
- A matching stored headline/report is classified as `UNVERIFIED` and blocks directional publication. If no matching record exists, status remains `NOT_CHECKED` rather than asserting that no market event exists. The pipeline never upgrades headline evidence to a verified fact, infers direction, or assigns probability.
- News read failures are surfaced as `READ_ERROR` with the exception class and keep the review blocked; they do not suppress technical analysis or fabricate a clean-news state.
- Added tests for same-analysis news evidence exposure, source/fact status preservation, publication blocking, and fail-closed cache read errors.
- This is a real backend integration of the existing RSS/news evidence path, but it does not prove live official-source coverage, full-article verification, causal impact, complete calendar correlation, or hosted worker continuity. Those remain explicit release gates.


## Economic-calendar context wired into recommendation review — 28 Nov 2026

- Extended the recommendation evidence gate with a separate calendar status. Unverified matching events require review; missing/stale/unavailable calendar data is explicitly NOT_CHECKED and blocks directional publication; only a fresh, complete read across the configured source adapters with a supported instrument-currency mapping can report NO_RELEVANT_EVENT for that configured scope.
- `StandaloneMarketAnalysisService` now accepts a cache/store-only calendar context provider and exposes the returned context in the existing analysis response and signal card. Matching events are surfaced with source, currency, schedule, impact and status; any matching event remains a review blocker rather than being translated into a directional signal.
- `StandaloneRuntime` reads the existing `SQLiteEconomicCalendarStore` over a bounded past-six-hours/future-24-hours window and filters by the instrument's known currency pair. It uses only the injected polling worker's source health and last-success timestamps; it performs no ad-hoc network fetch from the analysis request. Unsupported instrument-to-currency mappings remain NOT_CHECKED. A configured-source empty result is scoped explicitly and is not described as proof that no global event exists.
- Cancelled events are excluded; missing event currency may use a narrow ISO country-to-currency fallback for major markets. Source freshness requires every configured source to be in a successful state and within a bounded interval.
- Added tests for configured-scope no-event results, matching high-impact events requiring review, and calendar read failures remaining blocked. No event is used to infer market direction or profit probability.
- This connects the calendar ingestion store to Análise, but does not prove official publisher feed adapters are configured, that all global events are covered, or that the hosted poller survives deployment/restart. Those remain external gates. Current CI must validate the latest code head before this increment is considered passed.


- Refactored the economic-calendar cache logic out of `StandaloneRuntime` into the independently testable `integration/cached_economic_calendar_context.py`. Added regression coverage for currency-pair relevance, country-to-currency fallback, cancelled-event exclusion, unsupported instrument mappings, stale/unavailable source health, missing stores and timezone-naive clocks. Both selected-provider and tenant/account analyzers now receive the same read-only calendar context provider. The provider performs no network access; current exact code requires fresh CI.


## Net-cost robustness connection — 28 Nov 2026

- Added `analysis/net_return_robustness.py` to connect the explicit six-component transaction-cost model (spread, commission, slippage, swap, financing and conversion) to the existing PSR/DSR, block-bootstrap, rolling-stability and cost-stress diagnostics.
- Every strategy selection and OOS period requires gross return, positive capital-at-risk, and a complete cost breakdown. Missing/non-finite/negative costs, mixed account currencies, invalid timestamps, and net/stress returns at or below -100% are rejected. Unknown costs are never zero-filled.
- Computes net return and at-least-2x cost-stress return per aligned period. Requires aligned benchmark net returns and an explicit caller attestation that benchmark costs are included. The benchmark attestation and source IDs are not independently authenticated; response labels this as caller-asserted, not independently verified.
- Added strict mapping support so the existing Study request boundary can pass JSON payloads without constructing Python dataclasses. Exposed as the internal Study operation `evaluate_cost_adjusted_robustness`; no new visible area/UI was added.
- Added tests for net and stress arithmetic, caller-attested benchmark gating, incomplete cost rejection, mixed currency rejection, benchmark alignment and JSON payload handling; added a Study-area routing test. Results explicitly remain research-only, with `promotion_allowed=false` and `execution_authorized=false`.
- This does not yet make the registered OHLCV replay cost-aware automatically. It is a separate cost-adjusted robustness route that requires caller-provided per-period gross returns and cost evidence. Connecting actual replay fills/position sizing/contract specifications and independent broker fee evidence remains a release requirement.


- Cross-cutting release gates and the detailed evidence/acceptance map for work fronts 1–7 plus additional runtime, security, lineage, observability and recovery concerns are now consolidated in [ADVANCED_INTELLIGENCE_GAPS_20261128.md](ADVANCED_INTELLIGENCE_GAPS_20261128.md). This register deliberately separates present code from connected behavior and production proof.


## Research position sizing and risk-budget integration — 28 Nov 2026

- Added `analysis/position_sizing.py` with a fail-closed research sizing calculation from explicit instrument metadata: tick size/value, quantity minimum/maximum/step, margin per quantity unit and account currency.
- Sizing uses a risk budget, remaining portfolio risk budget, available margin, stop distance, explicit round-trip cost per unit and adverse slippage/gap buffers. Quantity is rounded down to the provider step; it is blocked below the provider minimum. Missing or invalid contract/cost provenance is rejected rather than guessed.
- Exposed the calculation through the existing Study handler as `calculate_research_position_size`, with explicit `INSUFFICIENT_OR_INVALID_RISK_INPUTS` response on invalid/missing inputs. No visible area was added.
- Added unit and Study integration tests for arithmetic, risk/margin caps, portfolio cap, missing costs and no execution side effects.
- Important boundary: instrument and cost source identifiers/timestamps are caller-attested, not independently authenticated provider evidence. FX conversion, contract discovery, portfolio correlation/concentration aggregation and actual stop-fill simulation remain open. This output is research-only, not an order instruction.
- CI for this increment must be checked on the exact latest branch head before it is called validated.


## Latest continuation — calibration and cost-aware Study replay (28 Nov 2026)

- Added a descriptive historical forecast-calibration evaluator to the existing Estudo route: Brier score, log loss, expected calibration error, reliability bins and Wilson intervals. It requires unique forecast IDs, aware forecast/outcome timestamps in the correct order, explicit outcome source provenance and, for net-profit labels, `ALL_COSTS_RECONCILED`. It does not generate forecasts, claim a calibrated probability model, persist unverified outcomes, or authorize promotion/execution.
- Added explicit per-trade cost accounting to the historical trial evaluator and registered strategy replay. The route accepts complete instrument tick metadata, per-trade quantity/capital-at-risk and a full per-lot cost breakdown. It calculates account-currency gross/net P&L, net win rate, net profit factor and net drawdown; scalar net metrics are recorded in the existing tenant-scoped immutable trial ledger.
- Missing cost inputs are never zero-filled. Ambiguous and pending trades are excluded from net metrics; a replay with no resolved trades is labelled `NO_RESOLVED_TRADES`. Cost and contract provenance remains caller-attested, and OHLCV simulation does not prove real bid/ask fills or broker-reconciled costs.
- Added calibration unit/route tests and costed-replay unit/ledger integration tests. The exact latest code and documentation head must pass a fresh full CI run before these increments can be called validated.
- No Lovable UI change, new visible area, EA, FOMO, order submission, money movement, REAL activation, merge or deployment.


## Learning provenance safety correction — 28 Nov 2026

- Audit found P51 incorrectly mapped P49 `MATCHED` to `VERIFIED`, although P49 only compares caller-supplied fields and does not authenticate the broker or source.
- P51 now reports `MATCHED_NOT_AUTHENTICATED`; P52 cannot turn that state into learning evidence. P128/P138/P139 tests now assert that caller-matched observations are not learning-eligible.
- `VERIFIED` is reserved for a future independently authenticated provider adapter. No training or strategy changes are permitted from the current caller-supplied P139 observations.
- This is a correctness/safety fix. Durable authenticated post-operation learning remains open.


## Durable post-operation learning journal — 28 Nov 2026

- Added tenant/subject-scoped append-only post-operation observation storage in the existing backed-up signal-evidence SQLite database.
- P139 can persist a complete post-demo handoff only when supplied a trusted tenant context. Same-cycle retries are idempotent; conflicting replays are rejected.
- Database triggers reject UPDATE/DELETE. Per-owner SHA-256 hash chains are verified when records are read; tampering is surfaced as an integrity error.
- P49 MATCHED is retained as investigation-only. No caller-supplied result is marked learning-eligible or used to train/alter a strategy. Independent broker/provider authentication remains a prerequisite.
- Standalone runtime constructs the store; foundation readiness checks its schema. Unit and P139 integration tests were added.
- This closes durable observation retention for the P139 boundary, not the broader authenticated learning lifecycle or production multi-replica storage.


## Web Push API/client connection — 28 Nov 2026

- The subscription WSGI boundary now exposes an authenticated VAPID public-key endpoint and validates the key format. Runtime accepts the deployment-managed public-key provider; the matched Web Push factory returns that provider alongside the encrypted subscription registry and delivery sink.
- Added an opt-in-only browser helper. Permission prompts and subscription calls occur only when the frontend explicitly invokes the method from a user action; no visible UI was changed.
- Fixed the service worker to consume the actual outbox `message` and `notification_id` fields rather than silently falling back to generic text and a shared tag.
- Tests cover the new endpoint, explicit opt-in client contract and push payload mapping.
- Still blocked on actual Lovable-hosted same-origin service-worker installation, secret-managed production configuration, provider delivery, and closed-app browser/device acceptance. The code path is not yet an end-to-end production push proof.


## Read-only learning journal API — 28 Nov 2026

- Added `GET /api/memory/operation-learning` to the standalone WSGI API. It resolves the trusted local or remote tenant context, bounds the requested history limit, returns only that owner's records, and exposes the investigation-only policy.
- Hash-chain integrity failures fail closed with service unavailable; the endpoint cannot create or alter observations, train a strategy, or authorize execution.
- Added API tests for owner scoping, missing storage and invalid limits.


## Durable statistical robustness assessments — 28 Nov 2026

- Cost-adjusted robustness assessments can now be recorded under tenant/subject/experiment/assessment IDs in the existing strategy ledger database.
- Records are canonicalized, SHA-256 fingerprinted and append-only at the SQLite layer; same-ID identical retries are idempotent and conflicting content is rejected.
- Study operation `evaluate_cost_adjusted_robustness` persists when explicit IDs are supplied; `cost_adjusted_robustness_history` reads the owner's history. Missing IDs do not silently create records.
- Only results with both `execution_authorized=false` and `promotion_allowed=false` are accepted. This is research audit persistence, not strategy promotion or a calibrated probability claim.
- Readiness schema and tests were extended.


## Robustness assessment integrity verification — 28 Nov 2026

- The assessment digest now binds tenant, subject, experiment ID, assessment ID, recorded timestamp and canonical result payload.
- Owner-scoped reads recompute the digest and reject payload/metadata tampering; database triggers reject UPDATE/DELETE. Bounded history reads still validate every assessment in the owner's experiment before returning the requested tail.
- Research-only authority flags are checked both on write and read.


## Strategy trial ledger append-only guards — 28 Nov 2026

- Existing tenant selection/holdout rows now have SQLite triggers rejecting UPDATE and DELETE, complementing the immutable conflict/idempotency checks already present in the application layer.
- Regression tests verify that selection/holdout trial rows and robustness assessment rows cannot be updated or deleted through normal SQL access.


## Lovable push acceptance contract — 28 Nov 2026

- Added `docs/LOVABLE_PUSH_INTEGRATION.md` with the exact runtime component injection, HTTPS/CORS/identity requirements, browser opt-in API, endpoints, secret-handling rules and real-device acceptance checklist.
- This is an integration contract, not proof that the hosted Lovable frontend has loaded the helper or that background delivery has passed on a real browser/device.


## Economic calendar source authority — 28 Nov 2026

- Calendar ingestion now rejects non-`OFFICIAL_PRIMARY` publisher tiers at service construction and requires explicit allowed hosts. General media/commentary sources cannot be used as event-calendar authorities.
- Added `docs/ECONOMIC_CALENDAR_SOURCE_CONFIGURATION.md` with official publisher starting points, event-field requirements, source freshness and real-host acceptance criteria.
- Live adapters for all institutions and global calendar coverage remain unproven.


## Foundation continuation — 28 November 2026 (latest work in this session)

- Corrected the contradictory REAL-authorization statement in `docs/STANDALONE_COMPLETION_ROADMAP.md`. The roadmap now explicitly keeps REAL dispatch, order submission and money movement disabled; no historical note, DEMO test, contract, provisioning step or UI selection can enable REAL. The retroactive audit now records this contradiction as corrected while keeping route-level review open.
- Hardened `TenantMarketSnapshotStore`: SQLite triggers now reject UPDATE and DELETE for tenant market snapshots. Tests cover both mutation rejections and checksum detection after simulated privileged trigger bypass.
- Hardened read-only foundation readiness: it now checks that both snapshot immutability triggers exist and reports a missing trigger as an incomplete schema. Added a regression test for a missing delete trigger.
- Latest branch head: `81a9370d6e39a83a5b16238aa6e4cb6a36f86fdc`. The immediately preceding application-code head `b0076d52405b7c98bee0b4fa30b3639bd47e9745` had CI run [46189541944](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46189541944) and combined CI/test statuses successful. The documentation and snapshot-integrity changes above are newer; no workflow run or commit status is yet visible for the exact latest head. They are committed but must not be called CI-validated until the new run passes.
- No PR merge, deployment, Lovable UI change, live-provider validation, push activation, order submission, money movement or REAL activation occurred.


- Follow-up readiness audit found that `tenant_market_snapshots` shares `tenant-signal-evidence.sqlite3` with the operation-learning journal but was not listed in the read-only schema inventory. Added all snapshot columns to the readiness contract and tests for a missing table and missing immutability trigger. This closes the inventory omission in code; the exact latest head remains awaiting CI.


## Follow-up CI repair — 28 November 2026

- The first CI run after adding required snapshot triggers correctly failed one existing readiness fixture: the fixture created signal-evidence, operation-learning and strategy-trial stores, but omitted the market-snapshot store now constructed by production runtime. The log reported 2,752 passed, 1 failed, 44 subtests passed.
- Updated `integration/test_standalone_foundation_status.py` to construct `TenantMarketSnapshotStore` in that shared-database fixture, matching production composition. No production code was weakened to satisfy the test.
- Re-run: [CI #9146](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46190907654). Observed at 28 Nov 2026: P1.9 robustness tests passed; full test suite passed; dependency security audit passed; Python compilation passed; Windows PowerShell validation passed. Production container build was still running at the last inspection, so container smoke tests and final CI conclusion remain pending.
- Current verified code head: `957023ae03578f414be09e4a4138beb99cb65aff`. No merge or deployment performed.


## Forecast calibration evidence path — 28 Nov 2026

- Audit found that `calibration_records` only reads rows with `out_of_sample=1`, while `record_forecast` previously had no way to set that field. Consequently, forecasts created through the store could never enter the calibration dataset; the default-zero schema silently left the path empty.
- `record_forecast` now accepts an explicit strict-boolean `out_of_sample` attestation, persists it at forecast creation, and returns a clearly labelled caller-attested eligibility state. Existing calls remain conservative by default (`False`). This flag is not independent proof of a valid temporal holdout and must not be used to claim production model calibration.
- Added SQLite guards: forecast identity/context/probability/time/holdout fields cannot be edited; deletion is blocked; only one transition from unresolved to a complete outcome resolution is permitted. The resolved record is then immutable.
- Added regression tests for explicit OOS eligibility, strict boolean validation, the default non-OOS path, and append-only/single-resolution behavior.
- Commits: `39afd09ff267858af0d8fdeb37721e09a0019dd8` (store) and `14c2e370597392542156c461d4e705add27d3d03` (tests).
- The new commits do not yet have a reported GitHub Actions run/status. This increment is committed but NOT CI-validated. Runtime production capture of forecasts and authenticated outcome reconciliation are still separate integration gates; no claim of end-to-end calibration is made.


- Follow-up hardening of the forecast resolution trigger now also rejects direct-SQL resolutions with invalid outcome values, unsupported provenance, malformed resolution timestamps, or timestamps not later than the original forecast. Regression tests cover these direct-SQL bypass attempts.
- Latest forecast store/test commits: `66c5d24709c78f07550c4fab780ef2489de5866b` and `943941cea87f78f38c9f3e93a39ede6770b4dce0`. They supersede the earlier first-pass commits noted above. Exact latest head still has no reported CI run/status; no validation claim.


## Forecast-calibration continuation — 28 Nov 2026

- Re-inspected the standalone runtime and EcosystemService: neither currently injects or calls TenantForecastAuditStore; the runtime does not yet capture model-generated probabilities or resolve outcomes from provider candles. The forecast audit store is therefore a research/storage primitive, not a connected live learning loop. No model-generated probability is currently authorized by this evidence.
- Found and fixed a SQLite three-valued-logic bypass in the resolution trigger: SQL NOT IN does not reject NULL by itself. The trigger now explicitly rejects NULL outcome and NULL provenance before validating their allowed values. Added direct-SQL regression tests for both bypass attempts.
- The explicit out_of_sample=True parameter remains caller-attested, not independently proven. It must not be represented as validated temporal holdout. Existing calibration evaluator is descriptive and does not approve a probability model.
- Latest commits in this increment: 890b1e51504ad1cc35f769e85d152ea78322627f (trigger) and 475381a929f44911f4b040b0e03ac1e326779c77 (tests). The exact latest head still requires a fresh full CI run.
- Next implementation gate: define a genuine model-produced forecast contract and time-window/holdout evidence, then inject a tenant-scoped store into the runtime and connect forecast creation/resolution only to complete fresh provider candles. Until then, capture/calibration readiness must remain NOT_CONFIGURED; no fabricated probabilities, manual study labels, or simulated outcomes may enter production calibration.


## Recommendation lineage gate — 28 November 2026

- Tightened the standalone analysis path so tenant-scoped `REAL_MARKET_DATA` cannot publish a directional signal unless the immutable market snapshot sink confirms `RECORDED` or `ALREADY_RECORDED`.
- Snapshot persistence failure or a missing snapshot sink now forces `AGUARDAR`, reports the missing lineage explicitly, and prevents both signal-evidence capture and outcome resolution from running against an unaudited snapshot.
- Added regression coverage for failed snapshot persistence and missing snapshot sink, including assertions that no evidence/outcome writes occur and execution remains disabled.
- This is a fail-closed lineage correction, not proof of provider authenticity: the existing provider boundary still requires live MT5/cTrader validation, and a successful local snapshot record does not independently authenticate the upstream broker.
- Code commit: `c200dbf9bb83a86eb4390df728af9d9d34f56bd8`; regression-test commit: `38762bdcdaae95aeeb76901a10d84e7de9e00593`. The ledger update follows these commits. Exact-head CI is required before calling this increment validated.
- No merge, deployment, Lovable UI change, REAL activation, order submission or money movement.


- Follow-up bypass review removed the possibility of skipping snapshot lineage by omitting tenant context: every `REAL_MARKET_DATA` analysis now requires a tenant-scoped snapshot confirmation; missing owner context prevents persistence and forces `AGUARDAR`. Added a regression test for this case.
- Follow-up code commit: `4b6320d6da60b8159919c515d7a4126b391e1072`; test commit: `5b8c8389697552c5469e5e105aed351ea9edccc7`. The exact latest head still requires CI.


### News host normalization and notification payload integrity — 28 November 2026
- News publisher policy and URL resolution now normalize Unicode hostnames through IDNA to a canonical ASCII DNS form, reject IP literals and malformed DNS labels, and consistently validate ports. Publisher matching still requires exactly one configured trusted policy and uses label-boundary subdomain matching.
- Added regression tests for Unicode/IDNA source matching, malformed labels, IP literals, and invalid URL ports.
- Notification outbox serialization now rejects non-standard JSON numeric values (NaN and positive/negative infinity), including values nested inside mappings/lists, before any event is persisted. This prevents non-portable payloads from reaching external delivery adapters.
- Added regression tests confirming invalid payloads are rejected without creating outbox events.
- Code commits: `563bc6e52a8a573f571ad1c217d0fd3d83451342` (news), `3a78b5ae9ad11b80c253b258f5ab4872d8c0d9f8` (outbox); test commits: `0b553f364896bbfb67ccfc6ddd55b5653dc22d2f` and `5b6ea74b7fe588756c806f0d537d48edcbb694cb`.
- These changes require exact-head CI. They do not prove live news-source truth, editorial independence, external push delivery, or hosted worker continuity.
- No merge, deployment, Lovable UI modification, REAL activation, order submission, or money movement.

### News cache freshness and worker shutdown hardening — 28 November 2026
- The RSS polling worker now clears its last-item cache after provider exceptions or an unconfigured/unavailable provider. This prevents a previously successful batch from remaining exposed as current news after the source goes stale.
- The worker exposes only items whose URLs pass HTTPS, credential, port and fragment validation; rejected URLs are excluded from the cached batch.
- Shutdown timeout is now validated as a finite value from 0 to 60 seconds, matching the bounded lifecycle behavior of the economic-calendar worker.
- Added regression tests for stale-cache clearing, filtering invalid URLs, and shutdown timeout bounds.
- Code commit: `ce457d86509882353271729a1a0f1f1805be2d77`; test commit: `67598c240fac0d4258204e837b59ff4bd22e2058`.
- The exact head has not yet been reported as CI-validated. This does not implement full-article extraction, independent fact verification, official publisher adapter provisioning, hosted worker continuity, or real-device notifications.
- No merge, deployment, Lovable UI change, REAL activation, order submission or money movement.

- Follow-up trust-boundary review moved headline-cache insertion until after the configured publisher resolver accepts the URL. A syntactically valid HTTPS URL from a publisher absent from the trusted host policy is now excluded from the cache as well as from persisted evidence. Added a regression test for resolver rejection.
- Follow-up code commit: `c2e04fb85b2c78255f02b75838124d8c31055a02`; test commit: `627a716cf56ea352907702679eae506856eb217a`. Exact-head CI remains required.

### Market-data freshness clock validation — 28 November 2026
- The broker-neutral runtime integrity gate now requires an offset-aware current timestamp. A naive host clock can no longer silently participate in stale-candle evaluation.
- Explicit timeframe intervals must be positive integers; booleans, floats, strings, zero and negative values are rejected before freshness arithmetic.
- Added regression tests for naive clocks and invalid interval values.
- Code commit: `7c56e025c8b1def8f1f538332f93ebf2601ca63e`; test commit: `7b40a3395278e652a2dbae2946cbee7a01ea59ac`.
- These are local contract hardening changes only. They do not prove broker clock synchronization, provider freshness, session-calendar correctness, reconnection behavior, or live MT5/cTrader operation. Exact-head CI and real DEMO connector tests remain required.
- No merge, deployment, Lovable UI change, REAL activation, order submission or money movement.

### Economic-calendar freshness budget hardening — 28 November 2026
- Calendar context previously trusted the worker-reported polling interval after a float conversion. Non-finite or extreme values could expand the freshness budget and mask stale official-source observations.
- The context provider now accepts only a real numeric, finite polling interval in the configured 30–3600 second range and caps the resulting freshness budget at two hours. Invalid diagnostics fall back to the conservative 10-minute budget rather than extending freshness.
- Added regression coverage for boolean, NaN, infinity, negative, extreme and string interval values; an 11-minute-old source must remain stale.
- Code commit: `bfeabca27eddc283dae13236c7bb1a650c1ffdbf`; test commit: `b0c277201a961e75d465210abfc76cb483bb36d8`.
- Exact-head CI and validation against live official calendar adapters remain outstanding. This does not prove global calendar completeness or live source delivery.


## CI regression correction — 28 November 2026

- Investigated failed CI run [46193615407](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46193615407) on head `3fcc3c159bbd838de0543b25158d331494d6dcbe`: P1.9 passed (17 tests), Windows PowerShell validation passed, and the full suite reported 2,824 passed plus 44 subtests, with three failures.
- Two failures exposed a diagnostic regression: the later recommendation evidence gate overwrote the earlier hard-stop reason for missing/failed immutable market snapshot lineage. The analysis now preserves the primary safety reason and appends the independent evidence-gate blockers.
- The third failure was a stale test fixture: it expected signal-evidence persistence without providing the newly mandatory immutable market-snapshot sink. The fixture now injects an explicit successful snapshot sink; production behavior remains fail-closed if snapshot lineage is absent.
- Code commit: `fd13b5ef1ba2f140e3c3d1248ce034346f8d2a9f`; test commit: `b3ff121c077dd108c8123f862427eb11b24301a8`.
- The corrected head has no CI workflow run or commit status yet. These corrections are not CI-validated until a fresh full run passes. PR remains draft and unmerged; no deployment, REAL activation, order execution or Lovable UI change.


### Backup readiness accuracy — 28 November 2026
- The foundation readiness endpoint previously labeled any available scheduler object as `SCHEDULED_LOCAL_ONLY`, even when its worker had stopped or its most recent backup had failed.
- Readiness now distinguishes a stopped worker, a running worker with no confirmed backup yet, a successful scheduled backup, and a degraded state after a failed/partial backup. It exposes the last backup status and timestamp without claiming off-host replication or restore validation.
- Added regression tests for stopped worker, first-run pending, and failed last backup.
- Code commit: `acd7ca22b763de2e2288128a936e9e715ad683d1`; test commit: `8b0e08f5775e47f1ccabe3537a189e536a42f1ad`.
- CI for the exact updated head is required. No real backup/restore, production storage, multi-replica operation, deployment, REAL activation, order execution or Lovable UI modification is claimed.


### Backup readiness regression correction — 28 November 2026
- CI run [46194245641](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46194245641) found that the three new scheduler-state tests supplied no runtime directory. The production status function correctly returned `NOT_AVAILABLE` before inspecting the scheduler, so the test setup—not the scheduler-state implementation—was invalid.
- Corrected the fixtures to provide a configured runtime directory while keeping the SQLite root isolated from real user data. The corrected test commit is `d36fba043fa373913c51f6473aff629398ef1939`.
- The failed run reported 2,827 passed, 44 subtests passed and 3 fixture failures; full pipeline steps after the suite were skipped. The corrected exact head requires a new full CI run before this increment can be considered validated.


### Backup status payload and notification-worker test synchronization — 28 November 2026
- CI run [46194323124](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46194323124) caught two follow-on issues after the fixture correction: the nested backup scheduler payload did not expose the normalized last-backup fields expected by its contract; and the notification-worker test observed the persisted retry before the worker had published the completed cycle result.
- The scheduler payload now includes `last_backup_status`, `last_backup_at`, and the verified `worker_running` value. The notification test now waits for both persisted redacted error and completed retry-cycle status, avoiding the race.
- Code/test commits: `1198c2a29973cd6312ba34d7811c2b621fec510c`, `04b70833c760a3fdb5846a6e84b4d4868e278185`. These changes require a fresh full CI run on the exact latest head.


### Shared-storage migration architecture baseline — 28 November 2026
- CI run [46194432971](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46194432971) passed all jobs, including the complete test suite, on commit `d937a9a3631f43f110cd9c157794d3b576b6c1b2`.
- Added `docs/SHARED_STORAGE_MIGRATION_DESIGN_20261128.md`, a runtime-derived inventory and end-to-end migration design covering fiscal queues/reviews, tenant/provider metadata, cTrader OAuth state and encrypted tokens, MT5 relay credentials/files, TradingView secrets/alerts, timeframe watches/results/leases/outbox, signal snapshots/outcomes/learning, decisions, assistant conversations, notifications, calendar/news stores, KMS, identity, backups and restore.
- The design defines transaction boundaries, tenant isolation, lease fencing, at-least-once outbox semantics, staged migration, reconciliation, multi-replica acceptance tests and rollback gates. It explicitly states that the current PostgreSQL adapter covers push subscriptions only and that no generic PostgreSQL migration has been implemented.
- No runtime backend or Lovable UI was changed. SQLite/single-runtime guard remains in force; SIMULAÇÃO/read-only remains the safety boundary. This is an architecture baseline, not a production-readiness claim.


### Storage inventory completeness pass — 28 November 2026
- Cross-checked the migration inventory against the complete `_DATABASES` readiness registry, not only the obvious runtime constructor calls.
- Added the optional security-audit and forecast-audit database surfaces and clarified that file presence/readiness is not proof that their writers are wired into the live runtime.
- Clarified exact news-evidence and economic-calendar database paths and the required preservation of provenance, freshness, deduplication and append-only evidence.
- This closes the documented inventory gap; the remaining implementation work is the actual identity/shared-database/repository/worker migration and runtime wiring, which is not claimed complete.


### Trusted identity runtime boundary verification — 28 November 2026
- Inspected `saas/identity.py`, `security/wsgi_identity.py` and the live `StandaloneRuntime` composition.
- Confirmed the standalone runtime currently requires static `CONTROLADOR_SINGLE_USER_IDENTITY` and constructs a fixed `local-single-user` tenant context. The identity boundary accepts an already trusted provider; the WSGI adapter accepts only server-injected verified claims. Neither authenticates credentials or manages browser sessions.
- Updated the migration design to state this concrete gap and prohibit treating the current single-user identity as production multi-tenant authentication.
- No authentication behavior was weakened or replaced with an unverified custom login. A real OIDC/session provider and verified middleware remain required before SaaS production.


### Atomic tenant storage capability contract — 28 November 2026
- Added runtime-checkable `TenantAtomicListStorage` protocol for the five atomic list/index mutation methods already implemented by `SQLiteTenantStorage`.
- Added tests proving the SQLite implementation satisfies the complete capability contract and a basic get/put/delete-only store does not falsely satisfy it.
- Documented that a future PostgreSQL/shared adapter must preserve these operations as single database transactions; implementing them as separate reads and writes is not acceptable.
- This change formalizes an existing behavior boundary and does not add a PostgreSQL backend, change runtime composition, or lift the SQLite/single-runtime guard.
- Commits: `a2f555091d9bbae34696f0e14121eee5c569a643`, `5a984beb3e00368aa18d042286c448e94627b94b`, `8ee888a18acb2742f41232e697e51136b62960c7`, `f0c0d32d0780c8bd74dbd156fc0f2da2c7fec4cf`.

### Cross-instance atomic tenant storage regression coverage — 28 November 2026
- Added concurrent regression tests using independent SQLiteTenantStorage instances against the same database file. This specifically verifies behavior beyond one Python object's in-process lock.
- Forty concurrent unique appends must all be retained exactly once; sixteen competing attempts to create the same record plus index must yield one winner and a consistent record/index pair.
- Test commit: 201fd1c0d7b0e0f0cdd0401b6048ad4c5bf0da85.
- These tests strengthen the SQLite reference implementation and define acceptance behavior for a future shared adapter. They do not prove PostgreSQL behavior, multi-host runtime readiness, or production storage. A fresh CI run on the updated head is required.

### Versioned migration runner foundation — 28 November 2026
- Added `security/schema_migrations.py`, a SQLite reference runner with strictly ordered version history, SHA-256 checksums, transactional DDL/history writes, write-lock serialization, checksum/name drift rejection, downgrade protection and rollback on failure.
- Added `security/test_schema_migrations.py` covering initial application, idempotent re-run, checksum/name drift, failed-migration rollback, version gaps/order, database-ahead protection and nested-transaction rejection.
- This is a tested-design candidate pending CI. It is not yet wired into existing domain-store initialization, does not migrate the 18 runtime database schemas, and is not a PostgreSQL migration runner. Existing startup behavior and SQLite topology guard remain unchanged.


### Migration SQL batch correctness hardening — 28 November 2026
- Hardened `security/schema_migrations.py` so multiple complete SQL statements on the same line are executed individually inside the runner's existing `BEGIN IMMEDIATE` transaction. This avoids SQLite's single-statement `execute` limitation without using `executescript`, which can implicitly commit and break migration atomicity.
- Added regression tests for multiple same-line DDL statements and trigger bodies containing internal semicolons, alongside the existing rollback/idempotency/drift tests.
- Commits: `d15d2fc2b14a0bb6e05904046d917e5db31c4a1b`, `37380cc2c5b9c35828767bfb4cddfb0ec1597e0a`, `526208dedf6c4d4efbe6a70504b3764b899096a5`.
- The exact latest code head has no reported GitHub Actions run or commit status yet. This change is committed but NOT CI-validated; it must not be described as tested or complete until the full pipeline passes.
- Remaining boundary unchanged: migrations are not yet wired into the 18 runtime stores/startup and do not provide PostgreSQL support. The SQLite/single-host guard remains active.


### Cross-connection migration serialization regression — 28 November 2026
- Added a regression test that starts two independent SQLite connections concurrently against the same file-backed database and asks both to apply the same migration set.
- The acceptance condition is one migration-history row and one schema change, with both callers returning the same final version. This exercises the `BEGIN IMMEDIATE` serialization contract across connections rather than relying on one connection or Python object.
- Test commit: `29709480fc2245d80fa35527010c0f3ee3b22100`.
- This test is committed but not locally executed in this session. CI status for the exact updated head must be checked before treating it as validated.


### SQL migration parser edge-case coverage — 28 November 2026
- Added a regression case for semicolons inside SQL string literals and comments. The migration scanner must not split a statement at a semicolon that is not a statement terminator.
- Test commit: `3d842e4042336ff3155c8e697a310222d3279219`.
- Together with same-line statements, trigger bodies, rollback and concurrent independent connections, this covers the principal statement-boundary and serialization risks in the SQLite migration primitive.
- These are committed test cases, not evidence of a passing test run. The current head still requires full CI execution; migration startup integration and PostgreSQL remain unimplemented.


### Migration scanner memory/complexity hardening — 28 November 2026
- Replaced per-character immutable-string concatenation in the SQLite SQL migration scanner with a mutable character buffer. This avoids repeatedly copying the entire pending statement for every character and reduces avoidable quadratic copying on long migration statements.
- Statement-boundary decisions still use SQLite's `complete_statement` parser, preserving the existing handling of same-line statements, comments, string literals and trigger bodies. The existing explicit transaction remains unchanged; `executescript` is still avoided.
- Code commit: `65b86e49b236358ad142730ec2c87f43b25de0f6`.
- This is a code-level performance hardening only. No local test execution or CI result is available for this commit yet; the migration runner remains SQLite-only and is not wired into the 18 runtime stores/startup.


## PostgreSQL tenant-store adapter increment — 29 November 2026

- Added `security/postgres_tenant_storage.py`, implementing the provider-neutral tenant storage boundary and all five atomic-list operations using PostgreSQL JSONB, tenant+subject scoping, transaction-scoped advisory locks, deterministic lock ordering for record/index writes, rollback on failure and bounded list validation.
- PostgreSQL readiness now remains false until the adapter successfully initializes its schema. A connection factory must explicitly attest both `shared_database=True` and `production_durable=True`; these flags are deployment assertions, not independent proof of backup, HA, TLS, access policy or operational durability.
- Added `security/test_postgres_tenant_storage.py` with contract, tenant-scope, attestation, schema-readiness, atomic-operation, invalid-input and rollback/cleanup tests using a fake DB-API connection.
- Commit `7e592a2574227a1a7f2632eae5ad0158e5f86f9e` hardens readiness gating; commit `897c884871cdfa6576577e041963ff5207b6703b` adds tests.
- No PostgreSQL server or production connection has been provisioned in this task. These are adapter unit tests, not live PostgreSQL concurrency/integration tests. No CI workflow run or commit status is visible for exact head `897c884871cdfa6576577e041963ff5207b6703b`; do not claim the new tests passed.
- Runtime still uses multiple SQLite stores and still enforces single-replica topology. The PostgreSQL adapter is not wired into StandaloneRuntime, no production data migration has occurred, and the SQLite topology guard must remain in place.


## PostgreSQL tenant storage readiness gate — 30 November 2026
- Hardened `PostgresTenantStorage` so every repository read, write and atomic-list operation fails closed until `initialize_schema()` has completed successfully. Previously, the adapter exposed `ready_for_production=False` but still allowed callers to attempt repository operations against an uninitialized schema.
- A schema re-initialization attempt now clears the readiness flag before opening the connection, so a failed re-check cannot leave stale readiness from an earlier successful initialization.
- Added regression coverage for read, write and atomic-list rejection before schema initialization. Existing operation tests initialize the schema explicitly and isolate their transaction counters from setup.
- Code commit: `352c7313f3acb396069255d7defb00dba70c70f0`; latest test commit: `760e4f47b1a0993b7d3c6797ab28c728f0a19ff9`.
- The rollback regression fixture now initializes the schema before simulating an INSERT failure, preserving the intended rollback assertion under the new readiness gate.
- Validation boundary: these are committed changes only. The exact new head still requires a fresh full CI run; no live PostgreSQL server, real multi-connection concurrency test, production identity, KMS, or runtime cutover is established by this change.
- Runtime remains SQLite-backed and single-replica. The SQLite topology guard stays active; no silent fallback, deployment, Lovable UI change, order execution, or REAL activation is permitted.


## PostgreSQL schema compatibility verification — 30 November 2026
- Strengthened `PostgresTenantStorage.initialize_schema()`: successful `CREATE TABLE IF NOT EXISTS` is no longer treated as sufficient evidence of readiness. This matters because PostgreSQL leaves a pre-existing incompatible table untouched when that statement uses `IF NOT EXISTS`.
- Before setting readiness, the adapter now checks the five required columns, their expected PostgreSQL types and nullability, the composite primary key `(tenant_id, subject_id, key)`, and the expected tenant/update index in the active schema.
- A failed compatibility check rolls back and leaves `ready_for_production=False`; a failed re-check also revokes any earlier readiness.
- Added regression coverage for incompatible pre-existing schema and readiness revocation after a failed re-check.
- Code commit: `047109b4caa10cf212aee9c058ba05475465317e`; test commit: `089bd3a938129ff56e8411998fda1cec5d1d16ad`.
- Validation boundary: fake-connection regression tests were added, but no live PostgreSQL server or migration against production-like legacy schemas was exercised here. Exact-head CI is still required. The runtime remains wired to local SQLite and the topology guard must continue blocking multi-replica deployment.


- Follow-up hardening: the readiness check now verifies the index definition and ordered columns, not merely the presence of an index with the expected name. Regression test asserts that the definition check remains part of schema verification. Code commit `60197170987640c4fcd198871f9e8bb7c850eb63`; test commit `95e41fbde6e4bc2b6e492ad1eab751b96b2012b9`. Exact-head CI and a live PostgreSQL verification remain pending.


## Remote identity boundary hardening — 30 November 2026
- Removed the unsafe behavior that treated the mere presence of a configurable HTTP identity header as authentication. Client-controlled headers can be forged and are no longer accepted as proof of identity.
- Remote mutations now require server-installed WSGI identity state: `controlador.authenticated is True` plus a canonical `TenantContext`. A shared bearer token or user-name header is not treated as a tenant identity.
- When `CONTROLADOR_REMOTE_ACCESS_REQUIRED=true`, remote `/api/*` reads are now also denied unless the same verified server-side tenant context is present. Loopback health checks remain available for the local supervisor.
- Added tests for spoofed-header rejection, valid server-installed context, missing tenant context, and remote API read protection.
- Commits: app mutation-boundary change `27fb9ec75492874056d7cf89a9bb1c6dac2317d3`; test change `124f18ec78496bedbf28535c2a1f80ac1123a920`; remote-read guard `fecd71a33d8b696277c61e403fd24e5fd2d1b109`; remote-read tests `c516263923de5ad8ebdc6defe5eecd0a8d429267`.
- Important remaining gap: this hardening consumes a trusted middleware context but does not itself implement OIDC discovery, JWKS signature verification, issuer/audience validation, key rotation, or deployment wiring that installs the context. Remote production access must remain disabled until that verifier is integrated and acceptance-tested. No identity header may be trusted directly from the public request.


## OIDC request middleware integration — 30 November 2026
- Added `security/oidc_identity_middleware.py`, a WSGI middleware that accepts only a Bearer access token passed to a deployment-configured verifier callable. It independently enforces exact issuer and audience, expiry, optional not-before, non-empty subject and non-empty tenant claim before constructing a canonical `TenantContext`.
- The verifier is loaded only from trusted server configuration (`CONTROLADOR_OIDC_VERIFIER=module:callable`); it is not selected by the request. Its deployment implementation must validate JWT signatures against trusted JWKS, restrict accepted algorithms, and handle key rotation. The middleware does not implement a JWKS client itself.
- The middleware installs the internal WSGI identity keys consumed by the API authorization boundary. `app.run()` now wraps the WSGI application with this middleware. Missing verifier/issuer/audience returns 503 for remote access; invalid or expired tokens return 401. Loopback local runtime remains available.
- Added regression tests for missing configuration, missing Bearer token, verifier rejection, issuer/audience/subject/tenant/expiry/not-before validation, spoofed HTTP identity headers, valid context propagation and loopback bypass.
- Commits: middleware `bdeae4ac00090ae354b1c7ca7b32bc7b51572646`; tests `48b024d5ccdb72d50c0a9fa3b65f77fd32533ab8`; configuration loading `fa4403b0852f8029d48cdd4d8223ca6fde1660f5`; WSGI startup wiring `169886f3aa45c8de6daa72a59af84b9047eb9aff`.
- Verification boundary: no real identity provider, JWKS endpoint, key rotation, OIDC discovery, hosted proxy, or production tenant claim mapping has been exercised. The verifier callable must be supplied and acceptance-tested by deployment before enabling remote access. The exact branch head still requires CI; do not treat unit test additions as executed tests.

- OIDC middleware follow-up: incoming Bearer tokens are now capped at 16 KiB before the configured verifier is invoked; oversized-token rejection has a regression test. Commits: middleware `cd548f2515386bfa97289557481c247c5846bb47`; test `11608ab85858596089c51361403211dc4bdce9a4`.

## Tenant repository backend selection — 30 November 2026

- Wired the existing tenant-state/provider-connection repository boundary in `StandaloneRuntime` through `security/tenant_storage_factory.py`.
- The host may select `CONTROLADOR_TENANT_STATE_BACKEND=postgresql` only when it injects a shared adapter that implements the complete `TenantAtomicListStorage` contract and reports `ready_for_production is True`. Missing, incomplete, or not-ready adapters fail startup; no SQLite fallback is attempted.
- SQLite remains the explicit local default. Unknown backend values and accidentally supplied adapters in SQLite mode are rejected.
- Added `security/test_tenant_storage_factory.py` for local selection, shared-adapter selection, missing/not-ready/incomplete adapter rejection, unknown backend rejection, and proof that failed PostgreSQL selection does not create a fallback SQLite file.
- This is the first bounded-context composition seam only. It does **not** migrate fiscal reserve, cTrader OAuth, MT5 relay, TradingView, signal evidence/learning, notifications, timeframe monitors, decision memory, assistant conversations, calendar/news, or backup metadata. Those repositories still use their existing SQLite implementations.
- The host has not supplied a real PostgreSQL connection factory/adapter to StandaloneRuntime; no PostgreSQL server, data export/import, row-count/checksum reconciliation, multi-connection test, backup/restore drill, or production cutover has been performed. Do not set the production backend flag until those deployment prerequisites are actually provisioned and verified.
- The new tests are committed but have not been executed in this session. Exact-head CI is required before treating this increment as validated. SQLite single-replica topology guard remains active.

## SQLite repository consumer inventory — 30 November 2026

- Added `docs/SQLITE_CONSUMER_MIGRATION_INVENTORY.md`, tracing the 14 SQLite database files directly constructed by `StandaloneRuntime` to their repository consumers, ownership model, write/transaction contract and migration priority.
- Explicitly separated the externally injected economic-calendar store, conditional news-evidence and audit/forecast stores, and per-tenant fiscal shard databases so the 14-file count is not mistaken for the entire persistence surface.
- Identified critical migration invariants: trusted tenant/subject ownership, fiscal multi-row atomicity, OAuth one-time state consumption, KMS-bound token ciphertext, immutable evidence and strategy hashes, outbox claim/ack semantics, and monitor lease owner-token fencing.
- Identified the fiscal database as a multi-repository transaction boundary and the signal-evidence database as a shared append-only evidence/learning boundary; neither may be split casually during migration.
- No repository was switched to PostgreSQL in this increment. No live data was exported/imported, no PostgreSQL transaction or multi-host test was run, and no SQLite topology guard was removed. The runtime remains on SQLite.
- The tenant-state factory composition seam from commits `b3eb97a` / `ec02baa` / `6a2aa7f` remains code-only pending host injection and real PostgreSQL validation. Exact-head CI is required for the current changes.

## Fiscal PostgreSQL contract mapping — 30 Nov 2026

- Inspected the three fiscal repositories, the atomic SQLite schema migration, the per-tenant fiscal shard factory, and tenant-fiscal backup/restore implementation.
- Added `docs/FISCAL_POSTGRES_MIGRATION_CONTRACT.md`, documenting the full shared-file and tenant-shard topology, table-level contracts, owner mapping, transaction/uniqueness rules, composite review foreign keys, append-only review guarantees, import/reconciliation protocol and required real-PostgreSQL acceptance tests.
- Linked the fiscal contract from `docs/SQLITE_CONSUMER_MIGRATION_INVENTORY.md`.
- Important finding: the existing SQLite `migrate_fiscal_schema()` is a single-owner migration and explicitly rejects multiple owners in its source tables. It cannot safely be repurposed as a multi-tenant PostgreSQL bulk importer. A separate verified ownership manifest and importer are required.
- This increment is contract mapping only. No PostgreSQL fiscal schema, repository adapter, runtime injection, export/import, reconciliation, real PostgreSQL test, backup/restore drill or cutover has been implemented.
- Commits: `4ea8d361e639583190fffd6b5767565a6aecf120` (fiscal contract), `e8388f6c82d47904415cde4b061cf04ed3537e46` (inventory link).
- Current PR #534 head: `e8388f6c82d47904415cde4b061cf04ed3537e46`; still draft, open, unmerged and reported non-mergeable. No workflow run or commit status was returned for this exact head. Do not describe it as CI-validated.

## Fiscal PostgreSQL relational schema — 30 November 2026

- Added `finance/postgres_migrations/0001_fiscal_relational_schema.sql` with six normalized fiscal tables: settings, reserve entries, foreign pending/reviews, and domestic pending/reviews.
- Preserved owner-scoped uniqueness, composite owner/pending foreign keys with RESTRICT semantics, database-enforced append-only review history, NUMERIC monetary/rate columns, and forced row-level security based on transaction-local `app.fiscal_owner_id`.
- Updated `docs/FISCAL_POSTGRES_MIGRATION_CONTRACT.md` to distinguish the initial schema artifact from a deployed/validated PostgreSQL database.
- This is **not** a completed migration: SQL has not been executed against PostgreSQL; no repository adapters, runtime injection, importer, ownership manifest, reconciliation, concurrency tests, PostgreSQL backup/restore drill or cutover exist. SQLite remains active and unchanged.
- Next bounded step: implement repository adapters matching the three existing fiscal repository APIs, then execute the migration and test RLS/constraints/transactions against a real PostgreSQL service. Do not mark this front complete based on the SQL file alone.

## Fiscal PostgreSQL live-test harness — 30 November 2026

- Added `finance/test_postgres_fiscal_schema.py`: an opt-in integration test that connects to a disposable real PostgreSQL database, creates an isolated schema and non-owner runtime role, applies the fiscal migration, and checks row-level tenant isolation, composite owner/pending foreign-key rejection, and database-enforced immutable review history.
- Added `.github/workflows/postgres-fiscal.yml` with a PostgreSQL 16 service so the test can run in CI on relevant pull-request and branch changes.
- Corrected the trigger assertion to expect PostgreSQL SQLSTATE 55000 (`ObjectNotInPrerequisiteState`).
- The workflow has been committed but has **not** run yet in the available session; no test is claimed as passed. The test currently validates the migration/schema security boundary only, not the Python repository adapters, import, concurrent posting, backup/restore or runtime integration.
- The three Python PostgreSQL fiscal repository adapters remain unimplemented. Existing SQLite repositories are unchanged and remain active.
- Relevant commits: `6f4d355ea7df93dea6c63326955699be7e74954f` (test), `7a1751f2bfa753f82db4b4b1118131aa18280885` (workflow), `fe0046eba4cbb0f592b9f76abf79078178e7ce9d` (SQLSTATE assertion), followed by this ledger update.

## Initial PostgreSQL fiscal repository adapters — 30 November 2026

- Added `finance/postgres_fiscal_repositories.py` with `PostgresFiscalReserve`, `PostgresFiscalPendingQueue`, and `PostgresFiscalDomesticPendingQueue`. The classes reuse the existing SQLite repositories' validation and return contracts while routing SQL through psycopg.
- Added transaction-local `app.fiscal_owner_id` setup for every owner-scoped statement, strict opaque tenant-owner validation, mixed-owner transaction rejection, and a transaction-scoped advisory lock for reserve idempotency checks.
- Adapters require a connection factory explicitly attesting `shared_database=True` and `production_durable=True`; they do not run DDL. `initialize_schema()` verifies the six tables, exact expected column sets, forced RLS, owner-isolation policies, and immutable-review triggers before setting readiness.
- Updated the fiscal SQL migration to store repository ISO timestamps as TEXT, matching the existing repository contract rather than silently relying on PostgreSQL casts.
- Added `psycopg[binary]>=3.2,<4` to `requirements.txt`.
- Extended `finance/test_postgres_fiscal_schema.py` to exercise reserve posting/summary and foreign/domestic pending queues through all three adapters under a non-owner login role, including tenant separation.
- Added/updated the PostgreSQL CI workflow to trigger on adapter changes. Latest inspected commit status has no status checks and no workflow run was returned. **No tests are claimed as passed.**
- The adapters are not integrated into `StandaloneRuntime`; SQLite remains the active runtime store. Import/export, ownership manifest, full reconciliation, concurrency stress, backup/restore, OIDC production verifier/JWKS, distributed queues, secrets and end-to-end runtime wiring remain open.
- Relevant commits: `9f54d4d2b95077fa874623d29fd1912b55182d37` (adapters), `5259cfbaef35ea258d4b7251bf6687be65c74e70` (adapter integration test), `c3d9ede151cfa2b6a4596b0a65002d894c8477b4` (timestamp contract correction), `d6cff83eb59aa61ce1d83032bad716ef02e8b594` (schema column verification), `001032e744056a943da88ce4ba4b5f5c2c42b541` (driver dependency), `5c56698a520095e66813c684c90cca307df35c46` (contract update).

## PostgreSQL fiscal integration evidence — 30 November 2026

- GitHub Actions run **46491502603** (`PostgreSQL fiscal schema contract`) completed with conclusion `success` for commit `edcb8c6cb3ed9d2752e739cb54d3a8b3fddde3c6`.
- The job's `Run live PostgreSQL fiscal schema tests` step completed successfully against the PostgreSQL 16 service. At that commit, the suite included schema/RLS/composite-FK/append-only checks and exercised all three initial repository adapters (reserve posting/summary, foreign pending intake, domestic pending intake, and cross-owner isolation).
- After that successful run, the adapter received stricter exact-column verification and cursor/lock-result handling refinements. The latest commit `adb6f73974090ced12fe9f0369c3a40020db50ef` has a new PostgreSQL contract run **46491559854** and general CI run **46491559921** both in progress at the latest inspection. Do not transfer the earlier success to the later commit until those reruns finish.
- This is evidence for the PostgreSQL fiscal schema and adapter test slice only. It does not validate source SQLite import/reconciliation, concurrent stress beyond the tested serialized operation, runtime injection, production identity provider, distributed workers, backups/restore, or full foundation acceptance.

## Standalone runtime fiscal backend selection — 30 November 2026

- Added `finance/fiscal_repository_factory.py` with explicit `sqlite` and `postgresql` selection. Unknown backends fail; PostgreSQL requires a host-injected attested connection factory; no SQLite fallback is permitted. SQLite remains the default.
- Updated `integration/standalone_runtime.py` to accept `fiscal_connection_factory` and select via `CONTROLADOR_FISCAL_BACKEND`. For PostgreSQL, the factory derives the canonical single-user opaque owner digest and requires all three adapters to verify their schema before startup continues. For SQLite, the prior migration/repository behavior is preserved.
- PostgreSQL adapters now accept both canonical `single:<sha256>` and `tenant:<sha256>` owner digests. The live adapter test now exercises the factory path and asserts that selecting PostgreSQL does not create the supplied SQLite fallback file.
- Important boundary: only the standalone runtime's single-user fiscal repositories are selectable through this new injection. `TenantFiscalStoreFactory` still creates per-tenant SQLite shards; multi-tenant fiscal request routing, shared PostgreSQL tenant factory, export/import, ownership manifest, reconciliation, backup/restore and remote OIDC production readiness remain open. The rest of StandaloneRuntime still has SQLite/process-local stores and retains its single-replica topology guard.
- New unit tests cover unknown backend rejection, missing PostgreSQL injection, ambiguous SQLite injection and preservation of the SQLite default.
- PostgreSQL CI run `46491559854` passed for adapter code commit `adb6f73974090ced12fe9f0369c3a40020db50ef`. A newer test update exercises factory selection and canonical single-user owner; its run was pending at the time of this entry. General CI remains pending.

## Fiscal SQLite snapshot export and PostgreSQL import — 30 November 2026

- Added `finance/fiscal_migration.py` with deterministic read-only export of the six fiscal tables, per-table row counts and SHA-256 content hashes, an aggregate snapshot hash, exact owner validation, SQLite `integrity_check` and `foreign_key_check`, and symlink/multiple-owner rejection.
- Added safe discovery/export of per-tenant fiscal shards. Ownership is read from persisted rows and never inferred from a shard filename.
- Added atomic, idempotent PostgreSQL import for one owner snapshot. It validates the snapshot's format, schema columns, per-table hashes, global hash and row ownership before connecting; imports parent tables before review children; uses transaction-local RLS owner context; uses `ON CONFLICT DO NOTHING` followed by complete owner-partition count/content reconciliation; any mismatch rolls the transaction back.
- Hash normalization makes SQLite floating-point and PostgreSQL NUMERIC values comparable without changing the original snapshot values used for import.
- Added SQLite export tests for deterministic hashes, multiple-owner rejection, expected-owner mismatch, symlink rejection, tenant shard discovery and tamper detection.
- Extended live PostgreSQL integration tests to import a tenant snapshot twice, verify idempotency, and read the reconciled reserve/foreign/domestic data through PostgreSQL repositories.
- Evidence: general CI run [46492396980](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46492396980) succeeded for commit `1f7a55dc08316473dbc496385e8b3be8772a5bf5` (full suite and Windows PowerShell validation). PostgreSQL 16 run [46492630305](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46492630305) succeeded for commit `1850ca31ee65735cead4252c44fe0be23bd89292`, including the new import/idempotency/reconciliation test.
- This is a validated import primitive, not a production migration: no real customer/production SQLite databases have been exported, no multi-database source inventory has been reconciled, no import receipt is durably persisted in PostgreSQL, no backup/restore rehearsal or cutover has occurred, and the runtime remains on SQLite by default.

## Durable fiscal import receipts — 30 November 2026

- Added `fiscal_migration_import_receipts` to the PostgreSQL migration with owner-scoped primary key `(owner_id, source_snapshot_sha256)`, validated SHA-256 format, source-kind constraint, JSONB manifest and database timestamp.
- Included the receipt table in forced RLS policies and adapter schema-readiness verification. A repository cannot report ready if the receipt table or owner policy is absent.
- `import_fiscal_snapshot` now writes the import receipt in the same PostgreSQL transaction only after all six fiscal data tables reconcile. Re-import of the same owner/hash is idempotent; an existing receipt with a different source kind or manifest aborts the transaction.
- Live PostgreSQL test now verifies exactly one durable receipt exists after two identical imports.
- The new receipt implementation is awaiting its current PostgreSQL and full CI reruns; earlier PostgreSQL import success does not yet validate this new receipt-table revision.

## Durable receipt hardening and cross-source coordinator — 30 November 2026

- Added a PostgreSQL trigger that makes `fiscal_migration_import_receipts` append-only. All three fiscal adapters now refuse readiness if the receipt table, its forced RLS policy, or its immutability trigger is absent.
- PostgreSQL 16 run [46493345777](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46493345777) passed for commit `05156099e950ce444a191257058af40bd094f6d6`, including receipt persistence, one-receipt idempotency and attempted-update rejection.
- Added `export_fiscal_sources` to build a global owner manifest across the shared fiscal database and every discovered tenant shard; it rejects duplicate owners across sources.
- Added `import_fiscal_sources` to validate the global manifest and import owners sequentially using per-owner atomic transactions and durable receipts. If a later owner fails, earlier completed owners can be safely reconciled again on retry.
- The new coordinator integration test is committed in `15846b05b185f62b11c26806a9a870144f815f6e`; its PostgreSQL workflow is queued/pending at this entry. The general full-suite rerun for the latest export/coordinator changes is also pending.
- Still not performed: export of the actual production/runtime SQLite files, complete source-to-target reconciliation of all live data, backup/restore drill, controlled cutover, or removal of SQLite.

## Multi-source fiscal import coordinator validation — 30 November 2026

- PostgreSQL 16 run [46493507760](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46493507760) completed successfully for commit `15846b05b185f62b11c26806a9a870144f815f6e`.
- The live test now exercises the global source manifest and resumable import coordinator, imports the snapshot, repeats the import, verifies the durable receipt, and confirms the imported reserve and both pending queues through the PostgreSQL adapters.
- The global coordinator has passed its PostgreSQL test slice. The full general CI run for that exact commit was still in progress at the latest inspection.

## PostgreSQL tenant-state RLS hardening — 30 November 2026

- Added `security/postgres_migrations/0001_tenant_state.sql` with forced RLS and a policy requiring both transaction-local `app.tenant_id` and `app.subject_id`.
- Updated `PostgresTenantStorage` so reads, writes, deletes and every atomic list/index transaction set both verified context values before accessing the table.
- Changed `initialize_schema()` from creating production tables to verifying a pre-applied schema: exact column set/types, composite primary key, index, forced RLS and the tenant/subject policy. This prevents an application runtime role from silently creating an unprotected table.
- Added runtime-role checks to reject superusers, BYPASSRLS roles and table owners. Added fake/unit coverage and a live PostgreSQL test for isolation across tenant and subject combinations, atomic list behavior, and direct-SQL cross-tenant write rejection.
- PostgreSQL run [46494130093](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46494130093) passed the live RLS integration test for commit `b0226cdbf3ad0f09591f37088f3586b0b56b70a2`. A subsequent test was added for rejecting a superuser connection; its updated rerun is pending.
- This hardens the existing PostgreSQL tenant-state adapter but does not migrate `tenant-state.sqlite3` data or switch the runtime default. SQLite remains default; host injection and data export/import/reconciliation are still required.

## PostgreSQL tenant-state role verification — 30 November 2026

- Corrected the schema verification expression after the first live run exposed a SQL grouping error; the corrected query separately reports schema validity and runtime-role safety.
- Live PostgreSQL storage-contract run [46494365149](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46494365149) passed on commit `bd41c149f3fa1a28df2c00343167665384864838`. It confirms the actual RLS isolation test and that a superuser connection is rejected before readiness.
- The general CI run for that commit was still running at the latest check.

## Tenant-state SQLite export/import and PostgreSQL RLS — 30 November 2026

- Added `security/tenant_state_migration.py` with deterministic, read-only export of the complete scoped `tenant_state` table, strict JSON validation, UTC timestamp normalization, per-tenant/subject row counts and hashes, and global snapshot hash. It refuses symlinks and the legacy unscoped table rather than silently omitting ambiguous data.
- Added atomic per-tenant/subject PostgreSQL import with forced-RLS preflight, conflict-safe inserts, full partition reconciliation, and resumable receipts. Re-import is idempotent; each subject partition commits only after exact content reconciliation.
- Extended `security/postgres_migrations/0001_tenant_state.sql` with an owner-scoped import receipt table, forced RLS policy and append-only trigger.
- Extended `PostgresTenantStorage.initialize_schema()` to verify both data and receipt tables, exact key constraints, forced RLS policies, immutable receipt trigger, and that the runtime role is neither superuser, BYPASSRLS nor table owner. It no longer creates production tables; migrations must be applied separately.
- Live PostgreSQL run [46495094205](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46495094205) passed for commit `d5d6c81e692c00bb3ce4420a842dc02fd99d1dd8`: tenant/subject isolation, direct SQL cross-tenant write rejection, source SQLite export, import of three distinct tenant/subject partitions, repeat-import idempotency, durable receipt and append-only receipt behavior.
- General CI for the same commit passed the full test suite and Windows PowerShell validation; production-container build/smoke checks were still running at the latest inspection.
- No actual runtime `tenant-state.sqlite3` file has been exported or migrated. SQLite remains the default backend until production source manifests, full reconciliation, backups and cutover approval are complete.

## Built-in production OIDC/JWKS verifier — 30 November 2026

- Added `security/oidc_jwks_verifier.py` as the default verifier callable. It performs OIDC discovery, exact issuer matching, HTTPS/host allowlisting for discovery and JWKS (including redirects), response-size limits, explicit RS256/ES256 algorithm allowlist, signature verification, issuer/audience/exp/iat/nbf checks, multi-audience `azp` enforcement, and canonical `sub`/`tenant_id` validation.
- Uses PyJWT's JWK client with a five-minute JWK-set cache and key-id lookup for key rotation; custom JWKS fetching preserves the last known-good cache on transient failures. The verifier never logs bearer tokens.
- `security/oidc_identity_middleware.py` now selects the built-in verifier by default when remote access is required; a host may still override it with `CONTROLADOR_OIDC_VERIFIER`.
- Added PyJWT to `requirements.txt` and CI setup. Added generated-RSA tests for signatures, algorithms, issuer, expiry, audience/azp, tenant claims and discovery host restrictions.
- Configuration and limitations are documented in `docs/OIDC_PRODUCTION_VERIFIER.md`.
- The OIDC verifier's current full CI run is pending. No real issuer, audience, tenant claim mapping, production JWKS endpoint, HTTPS proxy or multi-user deployment has been configured/tested. Do not mark production identity complete until those environment-specific checks pass.

### OIDC automated test evidence

The full test-suite step completed successfully for commit `34e65eb02dfad80187f85ef8edfef1fd7b9b3cb2`, including the generated-RSA OIDC verifier tests and middleware default-verifier test. The overall CI run [46495963886](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46495963886) was still completing dependency audit, compile and container checks at the latest inspection. This does not replace testing against the actual identity provider.


## Provider credential migration boundary — 30 November 2026

- Added [PROVIDER_CREDENTIAL_POSTGRES_MIGRATION_CONTRACT.md](PROVIDER_CREDENTIAL_POSTGRES_MIGRATION_CONTRACT.md) for the P0 cTrader OAuth state/token vaults and MT5 relay token vault. It specifies normalized PostgreSQL schemas, owner/subject RLS, the narrowly scoped one-time OAuth state consume function, KMS envelope/AAD continuity, hash-only relay token storage, transaction semantics, migration/reconciliation, and PostgreSQL runtime-role acceptance.
- This is a design/acceptance contract, not implementation of PostgreSQL vault adapters. SQLite remains the active runtime store; no production credential export, KMS provisioning, live provider handshake or cutover occurred.
- Current PR #534 remains draft/open/unmerged. The previously observed exact head `bfdfa1a3c445a6bc30a17bf63c1d472bc2ca48ba` had CI and PostgreSQL contract checks successful; this documentation commit requires its own CI result before it can be called validated.
- Next implementation step: build and test the OAuth state, encrypted OAuth token and MT5 relay-token PostgreSQL repositories against PostgreSQL 16 with a non-owner runtime role, including concurrent consume/rotation and KMS key-version tests.


## PostgreSQL provider credential repositories — implementation status

- Added relational migration `security/postgres_migrations/0002_provider_credential_vaults.sql`.
- Added `PostgresOAuthStateVault`, `PostgresOAuthTokenVault`, and `PostgresMT5RelayTokenVault` in `security/postgres_provider_credential_vaults.py`.
- Added PostgreSQL 16 integration tests covering atomic one-time OAuth state consumption under concurrent calls, encrypted token envelopes and tenant isolation, refresh-owner enumeration, relay token hash-only persistence, rotation/revocation, and concurrent rotations.
- Added dedicated GitHub Actions workflow `.github/workflows/postgres-provider-credentials.yml`.
- Security functions have PUBLIC execution revoked. Production must provision a dedicated NOLOGIN BYPASSRLS function-owner role and explicitly grant only the needed function EXECUTE privileges; the runtime application role must not BYPASSRLS.
- These are newly implemented adapters and test code, not yet CI-validated at the latest commit. Runtime remains SQLite; no production credential migration, KMS provisioning, cutover, or live broker connection has occurred.
- Next: wait for and inspect the PostgreSQL 16 workflow; fix any failures; add deployment role/grant provisioning and schema-readiness checks; then implement secret-safe snapshot/import/reconciliation and backup/restore before considering runtime selection.


## Provider credential PostgreSQL hardening continuation — 30 November 2026

- Inspected the failed provider-credential workflow [46497687986](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46497687986). The failure occurred during pytest collection: `ModuleNotFoundError: No module named 'security'`. PostgreSQL started successfully, but the test module never executed. The workflow now sets `PYTHONPATH: .`; commit [e551eba](https://github.com/tradekemily06-bit/Controlador-trade/commit/e551eba3e6d3d382a2e1ca1e30d401cd8033e3ca).
- Code review then found malformed/incomplete SQL in migration 0002. Rebuilt the migration so tables and RLS policies precede their SECURITY DEFINER functions, with complete function bodies and explicit PUBLIC revokes. Commit [5f9a783](https://github.com/tradekemily06-bit/Controlador-trade/commit/5f9a783c8293e75efb3ca387b67f7ab0e639f4b4).
- Updated the integration fixture to use a dedicated NOLOGIN+BYPASSRLS function owner, distinct from a normal LOGIN runtime role. The fixture asserts the three privileged functions are owned by that role and verifies role attributes before testing the vaults. Commit [73f2a79](https://github.com/tradekemily06-bit/Controlador-trade/commit/73f2a79c978a9f68f1f58cf1f28151d3dbcced6f).
- Added psql provisioning script [0003_provider_credential_role_grants.psql](../security/postgres_migrations/0003_provider_credential_role_grants.psql). It checks role attributes/table ownership, transfers function ownership, applies least-privilege table grants, grants only required function execution, and fails on failed read-back assertions. Latest script hardening commit [67df507](https://github.com/tradekemily06-bit/Controlador-trade/commit/67df507e38946e48dd7d9f144d64be7b5f6d9f20).
- The separate PostgreSQL fiscal workflow [46497687810](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46497687810) passed, and the general CI [46497687863](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46497687863) passed. The provider-vault workflow failed only at import collection on that earlier head; the repaired migration and hardened role fixture still require a fresh PostgreSQL 16 run.
- No production provisioning script has been executed, no SQLite vault data has been exported/imported/reconciled, no backup/restore/rollback drill has passed, and runtime selection remains SQLite. Do not switch runtime until all of those gates and the exact-head CI pass.


## Provider credential vault export/import and database-role hardening — 30 November 2026

- Rebuilt the malformed PostgreSQL 0002 migration and added dedicated NOLOGIN+BYPASSRLS SECURITY DEFINER ownership. The application, worker and importer roles are explicitly non-BYPASSRLS and are prohibited from owning vault tables.
- Added the psql deployment grant script with fail-closed role checks, least-privilege grants and read-back assertions. A dedicated importer role receives only SELECT/INSERT; it is still constrained by owner/subject RLS.
- Added signed secret-safe SQLite snapshot export and PostgreSQL import tooling. The export records snapshot hashes/sizes/schema versions, table and owner counts/checksums, and HMAC signature. OAuth state values and MT5 relay tokens remain digests only; OAuth token material remains encrypted ciphertext with key ID. No plaintext credential is exported or imported.
- Import defaults to a transactionally rolled-back dry run, validates signature and manifest reconciliation, rejects conflicting existing rows, supports exact idempotent re-import, and requires a KMS key-version validation callback for effective import.
- Added PostgreSQL integration coverage for import/dry-run/idempotency, role provisioning, and pg_dump/pg_restore preservation of vault rows, forced RLS and SECURITY DEFINER function ownership. PostgreSQL client tools are installed in the dedicated workflow.
- The earlier provider CI failure [46497687986](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46497687986) was a test-collection import-path error; no test executed in that run. The general CI [46497687863](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46497687863) and fiscal PostgreSQL workflow [46497687810](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46497687810) passed on the prior head. No CI result has yet been observed for the current set of provider migration/role/import/restore changes.
- No production role provisioning, live SQLite export, import, reconciliation, KMS validation, production backup/restore drill or rollback has occurred. SQLite remains the active runtime; no broker connection or real order execution has been enabled.


- Role-provisioning read-back also rejects superuser roles, inherited superuser/BYPASSRLS memberships, any membership on the four dedicated credential roles, and runtime ownership of the vault schema. The refresh worker has only EXECUTE on the bounded owner-enumeration function and no direct table privileges.


## Final credential-role and rollback test increment — 30 November 2026

- Tightened the psql role script to reject superusers, inherited privileged roles, any memberships on the dedicated function/app/worker/import roles, and runtime ownership of the dedicated vault schema/tables. It resets direct grants before re-applying the allowlist.
- Removed unnecessary DELETE grants from the application on OAuth token and MT5 relay tables. The refresh worker receives only EXECUTE on the bounded refresh-owner function and no direct table privileges. The importer has SELECT/INSERT only.
- Added integration assertions for the exact role grants, plus transactional rollback after a late archive conflict (earlier inserts must not survive), and pg_dump/pg_restore recovery of all vault data, forced RLS and function ownership.
- The new tests have not yet been observed running in GitHub Actions for the latest branch head. Do not report them as passed. The actual deployment database and roles are not available in this workflow, so production provisioning is still unexecuted.
- No production SQLite export/import, KMS key validation, data reconciliation, backup/restore drill or rollback has occurred. SQLite remains active; runtime cutover remains blocked.

 
## CI failure analysis and corrective changes — 30 November 2026

- Inspected failed PostgreSQL credential workflow run [46500570617](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46500570617) and general CI [46500570641](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46500570641).
- The three general-suite failures shared one export bug: the exporter queried generic table names, while the legacy SQLite databases use `tenant_oauth_states`, `tenant_oauth_tokens`, and `tenant_mt5_relay_tokens`. The exporter now maps logical archive names to the actual source tables.
- The PostgreSQL test fixture returned five values but two tests unpacked four; those tests now unpack the dedicated function-owner role as well. The fixture's OAuth state cleanup now has SELECT/INSERT/DELETE privileges, with SELECT constrained by forced tenant/subject RLS. The deployment role script grants the same scoped state-hash access; it does not expose plaintext OAuth state.
- The archive import integration test now revokes importer grants before dropping its temporary role, avoiding a teardown failure.
- The backup/restore test used a newer PostgreSQL client against PostgreSQL 16; the workflow now explicitly installs PostgreSQL 16 client utilities so `pg_restore` does not issue unsupported server settings.
- Added the missing standard-library `hmac` import to the archive signer/verifier.
- These corrections have been committed, but no subsequent CI result has yet been observed. They must not be described as passing until GitHub Actions executes the updated head.


## Provider credential runtime selection and live-migration preparation — 30 November 2026

- Added an atomic credential-vault backend factory and wired it into `StandaloneRuntime`. SQLite remains the default; PostgreSQL requires an injected shared/durable connection factory and is selected for all enabled provider credential vaults as one backend. No mixed backend and no silent SQLite fallback are permitted after PostgreSQL is selected.
- Added the environment bootstrap contract: `CONTROLADOR_PROVIDER_CREDENTIAL_BACKEND=postgresql` plus `CONTROLADOR_PROVIDER_CREDENTIAL_CONNECTION_FACTORY=module:callable`. The deployment callable must attest shared-database and durable behavior; the runtime also requires the production KMS cipher when cTrader OAuth is enabled.
- Added factory and bootstrap tests for SQLite default, PostgreSQL atomic selection, no SQLite file creation/fallback, invalid/missing/untrusted factory rejection, and runtime bootstrap dependency injection.
- Added [PROVIDER_CREDENTIAL_LIVE_MIGRATION_RUNBOOK.md](PROVIDER_CREDENTIAL_LIVE_MIGRATION_RUNBOOK.md), covering source paths, database roles, KMS/HMAC prerequisites, signed export, dry-run/effective import, reconciliation, backup/restore, rollback and cutover gates.
- PostgreSQL provider credential workflow passed on code head `27884bcac48120ec7a696969cea55ce77b8cfc9d`: [run 46502788088](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46502788088). PostgreSQL storage/fiscal workflow passed: [run 46502787697](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46502787697). Full CI's full test suite passed; dependency audit and final container checks were still running at the time of this update.
- The actual deployment connection-factory module, production database roles/credentials, KMS access, HMAC key and live SQLite files are not available here. No production role provisioning, credential export/import, KMS key validation, reconciliation, production backup/restore or rollback has occurred. The deployed runtime remains on SQLite; REAL trading and order execution remain disabled.


- Least-privilege refinement: the refresh-worker role now has EXECUTE only on `controlador_list_oauth_refresh_owners`; it receives no direct table privileges. The SECURITY DEFINER function owner performs the bounded token-owner read. The application role has no EXECUTE on this enumeration function.


## Final CI and refresh-worker privilege validation — 30 November 2026

- Tightened the worker role to function-only access: it can execute `controlador_list_oauth_refresh_owners`, but has no direct SELECT/INSERT/UPDATE/DELETE privileges on any vault table. The SECURITY DEFINER function owner performs the bounded owner enumeration. The app role cannot execute that function.
- The PostgreSQL integration fixture now uses separate application, refresh-worker, importer and NOLOGIN function-owner roles. It verifies that the worker can execute the bounded function but cannot directly read, insert, update or delete OAuth token rows.
- Latest verified code head: `60c980693b12b9ab7e7e637187c600d8a7ec8053`. PostgreSQL provider credential tests passed [run 46504041496](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46504041496); PostgreSQL storage/fiscal tests passed [run 46504041482](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46504041482); complete CI passed [run 46504041456](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46504041456), including full test suite, dependency audit, Python compilation, both container builds and both container health smoke tests. Required CI and test status contexts are successful.
- These are repository/CI validations, not production deployment evidence. No actual production role provisioning, live SQLite export, production KMS verification, import, reconciliation, production backup/restore or rollback has been performed. SQLite remains the deployed runtime backend until the deployment-specific runbook is executed and accepted.
