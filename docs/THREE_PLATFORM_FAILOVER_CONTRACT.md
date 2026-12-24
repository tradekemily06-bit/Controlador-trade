# Three-platform connectivity and failover contract

Status: design/acceptance contract only. This document does not enable trading, provision credentials, or claim any platform is connected.

## Goal

Allow the Controlador-trade to monitor MT5, TradingView, and IQ Option as distinct providers, select a usable source for analysis, and preserve continuity when one provider becomes unavailable. A provider is eligible only for capabilities it actually supplies.

## Platform capability boundaries

| Platform | Supported role in this project | What must be proven |
| --- | --- | --- |
| MetaTrader 5 | Broker-terminal data source; account/positions/quotes read-only first. Execution remains disabled. | A supported MT5 terminal/bridge is reachable; account environment is DEMO; quote/account timestamps are fresh; broker, server, account and symbol mapping are correct. |
| TradingView | Alert/event source through authenticated HTTPS webhook. It is not itself the broker execution venue. | A real alert from the user's chart arrives, signature/secret validation succeeds, event is deduplicated, source time and symbol are recorded, and no alert is treated as an order. |
| IQ Option | Separate provider integration, conditional on an authorized and documented interface. | Officially supported API/access terms, demo environment, quote/account read endpoints, symbol/contract mapping, and safe test method. Until proven, mark unsupported/unavailable; do not use unofficial reverse-engineered APIs or request account passwords. |

## Failover rules

1. Keep provider identity, account identity, environment, instrument, quote timestamp, and capability separate. Never merge provider records into one synthetic account.
2. Select an alternate source only when it matches the requested instrument/market, has fresh data, is authenticated, and its capability is sufficient for the requested action.
3. TradingView alerts may inform analysis but cannot be selected as an execution venue.
4. Similar-looking symbols are not equivalent. Require an explicit, verified mapping for broker suffixes, contract type, expiry, tick size, quote currency, trading hours, and price precision.
5. A failover changes the data/venue route for a new decision only. It must not copy, duplicate, reopen, or silently migrate an existing position/order between platforms.
6. If no eligible provider remains, fail closed: publish WAIT / unavailable and do not submit an order.
7. Detect stale quotes, clock skew, duplicate events, reconnect loops, rate limits, market closure, maintenance, and account/environment mismatch.
8. Record an auditable reason for every provider selection, rejection, failover, and recovery.

## Safe test stages

### Stage 0 — configuration inventory
- Identify the exact MT5 broker/server and confirm the account is DEMO.
- Identify the TradingView webhook alert and the exact instrument/timeframe.
- Verify whether IQ Option offers an authorized API for the user's account/region. If not, leave it disabled.
- Never request or store passwords in the web UI or chat.

### Stage 1 — read-only MT5 proof
- Establish terminal connectivity without calling any order-mutating function.
- Read only terminal/account metadata, account currency, and the explicitly selected symbol's current tick.
- Do not call `positions_get`; existing positions are outside the scope of this first proof and must remain untouched.
- Compare the environment with DEMO and verify quote freshness/clock.
- Do not modify, close, copy, or otherwise interact with any existing position.

### Stage 2 — TradingView webhook proof
- Provision a per-connection random secret through a secure server-side flow.
- Send a test alert from TradingView; verify authentication, event idempotency, source timestamp, symbol, and persistence.
- Confirm that the alert is stored as an observation, never as an order or validated trading signal.

### Stage 3 — IQ Option capability proof
- Proceed only with official, authorized interface documentation and an approved DEMO account path.
- First prove read-only quotes/account status. No unofficial package, browser scraping, credential sharing, or live operation.

### Stage 4 — continuity tests
- Simulate provider loss/recovery in a controlled test harness.
- Verify stale-source rejection, compatible-source selection, duplicate suppression, and WAIT when no compatible source exists.
- Verify that switching sources never creates or migrates an order/position.

### Stage 5 — independent hosting
- MT5's official Python integration communicates with an installed desktop terminal. A cloud Linux web service alone does not provide that Windows terminal. A continuously available Windows host/VPS or an officially supported broker API would be needed for PC-independent MT5 connectivity; cost must be disclosed and approved first.
- Prove hosted uptime, secret rotation, monitoring, recovery, persistent storage, and multi-device behavior before claiming 24/7 readiness.

## Acceptance criteria

- Each provider has independent connection status, last successful heartbeat, last source timestamp, environment, supported capabilities, and failure reason.
- ONLINE means a recent authenticated source event/heartbeat was actually received; a user-entered flag or saved connection row is not sufficient.
- Stale, unauthenticated, mismatched, unsupported, or unverified providers are ineligible.
- Failover is deterministic, logged, and fail-closed.
- Tests prove no order APIs are called and no existing positions are mutated.
- A provider is not called connected until an end-to-end DEMO read-only test passes.

## Current implementation facts (baseline inspection)

- The Lovable app already has a TradingView webhook receiver that stores alerts as market observations and explicitly marks candles/continuous data unavailable.
- The app has an authenticated broker-history ingestion endpoint using HMAC signatures; it is not by itself a live quote/account bridge.
- The current connection form can create connection metadata and toggle a requested state; that is not proof of a live provider session.
- The roadmap still lists MT5 bridge integration and real TradingView alert validation as pending.
- This contract is not wired into the app's routing/selection logic and does not change execution permissions.


## User-confirmed MT5 DEMO target

The user's previously supplied account details identify the MT5 broker entity as Raw Trading Ltd (IC Markets) and the exact DEMO server as `ICMarketsSC-Demo`. Do not copy account login identifiers or credentials into source code, tests, logs, or documentation.

A read-only first-probe implementation now exists at:
- `execution/icmarkets_mt5_readonly.py`
- `tests/test_icmarkets_mt5_readonly.py`

It checks terminal connectivity, exact server, DEMO trade mode, account metadata, and a fresh EURUSD bid/ask. The CLI reports only whether account values are available; it does not print balance or equity. It does not call order_check, order_send, positions_get, or any position mutation method. It is not wired to the app or remote runtime yet. A passing unit test with a fake MT5 module is not proof of a real broker connection.
