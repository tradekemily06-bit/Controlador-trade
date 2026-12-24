"""Authenticated, read-only MT5 snapshot transport primitives.

This module does not expose an HTTP route or persist data. Production callers
must provide an atomic, durable nonce consumer (for example, a PostgreSQL
unique constraint) before accepting snapshots.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import datetime, timezone
from typing import Any, Callable


MAX_SNAPSHOT_BYTES = 16_384
MAX_CLOCK_SKEW_SECONDS = 90
MAX_QUOTE_AGE_SECONDS = 30
NONCE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
SIGNATURE_PATTERN = re.compile(r"^[a-f0-9]{64}$")


class MT5SnapshotTransportError(ValueError):
    """Raised when a signed MT5 snapshot is invalid or unsafe to accept."""


def snapshot_signature(secret: bytes, timestamp: str, nonce: str, raw_body: bytes) -> str:
    """Return HMAC-SHA256 over timestamp, nonce and the exact transmitted body."""
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise MT5SnapshotTransportError("transport secret must contain at least 32 bytes")
    message = timestamp.encode("ascii") + b"\\n" + nonce.encode("ascii") + b"\\n" + raw_body
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def verify_readonly_mt5_snapshot(
    *,
    raw_body: bytes,
    timestamp: str,
    nonce: str,
    signature: str,
    secret: bytes,
    consume_nonce: Callable[[str, int], bool],
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Verify an IC Markets DEMO snapshot and atomically consume its nonce.

    consume_nonce(nonce, expires_at_epoch) must be backed by durable shared
    storage and return True only when the nonce was inserted for the first time.
    An in-memory dictionary is not sufficient for a multi-worker deployment.
    """
    now = int(datetime.now(timezone.utc).timestamp()) if now_epoch is None else int(now_epoch)
    if not isinstance(raw_body, bytes) or not raw_body or len(raw_body) > MAX_SNAPSHOT_BYTES:
        raise MT5SnapshotTransportError("snapshot body is empty or too large")
    if not re.fullmatch(r"^[0-9]{10}$", timestamp):
        raise MT5SnapshotTransportError("invalid timestamp")
    sent_at = int(timestamp)
    if abs(now - sent_at) > MAX_CLOCK_SKEW_SECONDS:
        raise MT5SnapshotTransportError("timestamp outside accepted clock window")
    if not NONCE_PATTERN.fullmatch(nonce):
        raise MT5SnapshotTransportError("invalid nonce")
    if not SIGNATURE_PATTERN.fullmatch(signature):
        raise MT5SnapshotTransportError("invalid signature")
    expected = snapshot_signature(secret, timestamp, nonce, raw_body)
    if not hmac.compare_digest(expected, signature):
        raise MT5SnapshotTransportError("signature mismatch")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MT5SnapshotTransportError("invalid JSON") from exc
    if not isinstance(payload, dict):
        raise MT5SnapshotTransportError("snapshot must be a JSON object")

    required = {
        "provider", "broker_server", "connected", "demo",
        "symbol", "bid", "ask", "quote_time_utc",
    }
    if set(payload) != required:
        raise MT5SnapshotTransportError("unexpected or missing snapshot fields")
    if payload["provider"] != "mt5" or payload["broker_server"] != "ICMarketsSC-Demo":
        raise MT5SnapshotTransportError("provider or broker server is not authorized")
    if payload["connected"] is not True or payload["demo"] is not True:
        raise MT5SnapshotTransportError("only a connected DEMO account is accepted")
    symbol = payload["symbol"]
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9._-]{3,20}", symbol):
        raise MT5SnapshotTransportError("invalid symbol")
    bid, ask = payload["bid"], payload["ask"]
    if (isinstance(bid, bool) or isinstance(ask, bool)
            or not isinstance(bid, (int, float)) or not isinstance(ask, (int, float))
            or bid <= 0 or ask < bid):
        raise MT5SnapshotTransportError("invalid bid/ask")
    try:
        quote_time = datetime.fromisoformat(str(payload["quote_time_utc"]).replace("Z", "+00:00"))
    except ValueError as exc:
        raise MT5SnapshotTransportError("invalid quote timestamp") from exc
    if quote_time.tzinfo is None:
        raise MT5SnapshotTransportError("quote timestamp must include timezone")
    quote_age = now - int(quote_time.astimezone(timezone.utc).timestamp())
    if quote_age < -5 or quote_age > MAX_QUOTE_AGE_SECONDS:
        raise MT5SnapshotTransportError("quote is stale or from the future")

    # Consume only after all cryptographic and payload checks pass. The storage
    # implementation must make this insert atomic across all application workers.
    if not consume_nonce(nonce, now + MAX_CLOCK_SKEW_SECONDS):
        raise MT5SnapshotTransportError("replayed nonce")
    return {
        "provider": "mt5",
        "broker_server": "ICMarketsSC-Demo",
        "connected": True,
        "demo": True,
        "symbol": symbol,
        "bid": float(bid),
        "ask": float(ask),
        "quote_time_utc": quote_time.astimezone(timezone.utc).isoformat(),
        "quote_age_seconds": quote_age,
        "execution_allowed": False,
    }
