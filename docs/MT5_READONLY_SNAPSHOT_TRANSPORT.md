# MT5 read-only snapshot transport — implementation boundary

Status: cryptographic verifier and unit tests exist; no HTTP route or live transport is enabled.

## Protocol

The Windows MT5 bridge sends a small JSON snapshot to a dedicated HTTPS endpoint using:
- `X-Controlador-Timestamp`: Unix seconds (10 digits)
- `X-Controlador-Nonce`: random 16–128 character URL-safe value, unique per request
- `X-Controlador-Signature`: lowercase HMAC-SHA256 hex digest

The signed bytes are exactly:

```text
timestamp + newline + nonce + newline + raw_request_body
```

The HMAC key is a random secret of at least 32 bytes. It must be provisioned only through a secure server-side secret manager and a protected Windows environment variable. Never put it in the app bundle, browser storage, source code, screenshots, chat, or logs.

## Server verification

`integration/mt5_snapshot_transport.py` validates the signature, a 90-second request clock window, a fresh quote (maximum age 30 seconds), the exact IC Markets DEMO server, and the DEMO/connected flags. It rejects unexpected fields, including account login identifiers. The accepted response explicitly sets `execution_allowed: false`.

`consume_nonce(nonce, expires_at)` is an injected storage operation. Production must implement it with a durable, atomic, shared store (for example, a PostgreSQL table with a unique constraint on nonce). An in-memory cache is not acceptable for multiple workers, restarts, or hosted deployments. The verifier is deliberately not connected to a route until this persistence requirement is met.

## Not yet implemented or proven

- No HTTP endpoint receives this snapshot yet.
- No transport secret has been generated or configured.
- No Windows sender has transmitted a signed snapshot.
- No real MT5 session has been tested from this code.
- No snapshot is yet displayed in Lovable.
- No connection to IQ Option is implied.
- No order, position read, order mutation, or real-account execution is supported.

## Safe acceptance sequence

1. Implement and test the durable nonce table and dedicated HTTPS route.
2. Provision a random per-connection secret through a secure form; never collect it in chat.
3. Add the Windows sender that signs only the reduced read-only snapshot.
4. Test with ICMarketsSC-Demo and EURUSD, then verify the received event and freshness in the app.
5. Simulate stale/replayed/incorrect-server messages and confirm rejection.
6. Keep all execution paths disabled throughout.
