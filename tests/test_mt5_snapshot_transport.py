import json
from datetime import datetime, timezone

import pytest

from integration.mt5_snapshot_transport import (
    MT5SnapshotTransportError,
    snapshot_signature,
    verify_readonly_mt5_snapshot,
)


SECRET = b"test-only-secret-with-at-least-32-bytes!!"
NOW = 1_800_000_000


class NonceStore:
    def __init__(self):
        self.values = {}

    def consume(self, nonce, expires_at):
        if nonce in self.values:
            return False
        self.values[nonce] = expires_at
        return True


def make_request(*, overrides=None, nonce="nonce_for_test_0001", timestamp=str(NOW)):
    payload = {
        "provider": "mt5",
        "brokerServer": "ICMarketsSC-Demo",
        "connected": True,
        "demo": True,
        "symbol": "EURUSD",
        "bid": 1.1,
        "ask": 1.1002,
        "quoteTimeUtc": datetime.fromtimestamp(NOW - 5, timezone.utc).isoformat(),
    }
    payload.update(overrides or {})
    raw = json.dumps(payload, separators=(",", ":")).encode()
    signature = snapshot_signature(SECRET, timestamp, nonce, raw)
    return raw, timestamp, nonce, signature


def verify(request, store):
    raw, timestamp, nonce, signature = request
    return verify_readonly_mt5_snapshot(
        raw_body=raw,
        timestamp=timestamp,
        nonce=nonce,
        signature=signature,
        secret=SECRET,
        consume_nonce=store.consume,
        now_epoch=NOW,
    )


def test_accepts_signed_fresh_icmarkets_demo_snapshot_without_execution():
    store = NonceStore()
    result = verify(make_request(), store)
    assert result["connected"] is True
    assert result["demo"] is True
    assert result["broker_server"] == "ICMarketsSC-Demo"
    assert result["execution_allowed"] is False
    assert result["symbol"] == "EURUSD"


def test_rejects_legacy_snake_case_payload_instead_of_wire_contract():
    raw, timestamp, nonce, _ = make_request()
    payload = json.loads(raw)
    payload["broker_server"] = payload.pop("brokerServer")
    payload["quote_time_utc"] = payload.pop("quoteTimeUtc")
    legacy_raw = json.dumps(payload, separators=(",", ":")).encode()
    signature = snapshot_signature(SECRET, timestamp, nonce, legacy_raw)
    with pytest.raises(MT5SnapshotTransportError, match="fields"):
        verify((legacy_raw, timestamp, nonce, signature), NonceStore())


def test_rejects_replayed_nonce():
    store = NonceStore()
    request = make_request()
    verify(request, store)
    with pytest.raises(MT5SnapshotTransportError, match="replayed"):
        verify(request, store)


@pytest.mark.parametrize(
    "overrides",
    [
        {"brokerServer": "ICMarketsSC-Live"},
        {"demo": False},
        {"connected": False},
        {"ask": 1.0},
        {"quoteTimeUtc": datetime.fromtimestamp(NOW - 90, timezone.utc).isoformat()},
        {"account_login": "must-not-be-accepted"},
    ],
)
def test_rejects_unsafe_or_unexpected_payload_fields(overrides):
    with pytest.raises(MT5SnapshotTransportError):
        verify(make_request(overrides=overrides), NonceStore())


def test_rejects_bad_signature_without_consuming_nonce():
    raw, timestamp, nonce, signature = make_request()
    with pytest.raises(MT5SnapshotTransportError, match="signature"):
        verify((raw, timestamp, nonce, "0" * 64), NonceStore())


def test_rejects_old_timestamp():
    request = make_request(timestamp=str(NOW - 120))
    with pytest.raises(MT5SnapshotTransportError, match="clock"):
        verify(request, NonceStore())


def test_rejects_short_secret():
    with pytest.raises(MT5SnapshotTransportError, match="32 bytes"):
        snapshot_signature(b"short", str(NOW), "nonce_for_test_0001", b"{}")
