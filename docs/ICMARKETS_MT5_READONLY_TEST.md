# IC Markets MT5 DEMO — local read-only connectivity test

This is a local Windows test. It does not deploy the bridge, expose a network port, enable order execution, or alter any position.

## Prerequisites

- Windows with the MetaTrader 5 desktop terminal installed.
- The user's IC Markets DEMO account logged into that terminal.
- Python installed and available as `python`.
- Run from the Controlador-trade repository root.

The MT5 Python package is intentionally kept out of the Linux/cloud `requirements.txt`. Install the optional Windows dependency only in the Windows environment that has the MT5 terminal:

```powershell
python -m pip install -r requirements-mt5.txt
```

## Run the read-only probe

If the IC Markets terminal is already the terminal selected by the MT5 Python package:

```powershell
python -m execution.icmarkets_mt5_readonly
```

If multiple MT5 terminals are installed, provide the exact path to the IC Markets `terminal64.exe`:

```powershell
python -m execution.icmarkets_mt5_readonly --terminal-path "C:\\Program Files\\IC Markets MT5 Terminal\\terminal64.exe"
```

The path above is only an example. Use the actual path on the user's PC; do not assume the example folder exists.

The probe must confirm:
- Server exactly `ICMarketsSC-Demo`.
- Account trade mode is DEMO.
- Terminal is connected.
- EURUSD bid/ask are valid and no older than 30 seconds.
- The terminal is shut down from the Python API after the read.

The command prints server, currency, symbol, bid/ask, quote timestamp and freshness. It deliberately does not print account login, balance or equity. It never calls `order_check`, `order_send`, `positions_get`, or any position mutation method.

## Expected result

A successful local proof includes JSON fields:
- `connected: true`
- `demo: true`
- `server: ICMarketsSC-Demo`
- `execution: DISABLED`

A failed check prints a reason and exits non-zero. Do not change account/server settings to force a pass.

## What this does not prove

- It does not send data to the hosted Controlador yet.
- It does not prove a 24/7 remote bridge.
- It does not prove TradingView or IQ Option integration.
- It does not authorize or execute trades.

After the local read-only proof, a separate authenticated bridge transport and server-side freshness/identity checks are required. No credentials should be copied into source files, chat, logs, or browser storage.
