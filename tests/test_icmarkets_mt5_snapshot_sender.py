import json
from datetime import datetime, timezone
from types import SimpleNamespace
import pytest

from execution import icmarkets_mt5_snapshot_sender as sender


def _snapshot():
    return SimpleNamespace(
        broker_server="ICMarketsSC-Demo",
        account_currency="USD",
        balance=10_000.0,
        equity=10_100.0,
        symbol="EURUSD",
        bid=1.1,
        ask=1.1002,
        quote_time_utc=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
        quote_age_seconds=1.0,
        connected=True,
        demo=True,
    )


def test_main_sends_only_demo_quote_fields_and_never_account_values(monkeypatch, capsys):
    captured = {}

    class FakeProbe:
        def __init__(self, config):
            assert config.expected_server == "ICMarketsSC-Demo"

        def read_snapshot(self):
            return _snapshot()

    def fake_post(url, secret, payload):
        captured.update(payload)
        assert url == "https://example.invalid/mt5/snapshot"
        assert secret == "x" * 40
        return 202, {"received": True}

    monkeypatch.setattr(sender, "ICMarketsMT5ReadOnlyProbe", FakeProbe)
    monkeypatch.setattr(sender, "_post_snapshot", fake_post)
    monkeypatch.setenv("CONTROLADOR_MT5_BRIDGE_SECRET", "x" * 40)
    monkeypatch.setenv("CONTROLADOR_MT5_SNAPSHOT_URL", "https://example.invalid/mt5/snapshot")
    monkeypatch.setattr("sys.argv", ["sender", "--symbol", "EURUSD"])

    assert sender.main() == 0
    assert set(captured) == {
        "provider",
        "brokerServer",
        "connected",
        "demo",
        "symbol",
        "bid",
        "ask",
        "quoteTimeUtc",
    }
    assert captured["demo"] is True
    assert captured["brokerServer"] == "ICMarketsSC-Demo"
    assert "balance" not in captured
    assert "equity" not in captured
    assert "account_currency" not in captured
    output = json.loads(capsys.readouterr().out)
    assert output["server_confirmed"] is True
    assert output["execution"] == "DISABLED"


def test_post_snapshot_rejects_non_https_and_embedded_credentials():
    payload = {"provider": "mt5"}
    with pytest.raises(ValueError, match="HTTPS"):
        sender._post_snapshot("http://example.invalid/mt5", "x" * 40, payload)
    with pytest.raises(ValueError, match="HTTPS"):
        sender._post_snapshot("https://user:pass@example.invalid/mt5", "x" * 40, payload)


def test_post_snapshot_rejects_short_secret():
    with pytest.raises(ValueError, match="[Ss]egredo"):
        sender._post_snapshot("https://example.invalid/mt5", "short", {"provider": "mt5"})


def test_post_snapshot_returns_safe_error_without_response_body(monkeypatch):
    def reject(_request, timeout):
        raise sender.urllib.error.HTTPError(
            "https://example.invalid/mt5",
            401,
            "unauthorized",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr(sender.urllib.request, "urlopen", reject)
    status, result = sender._post_snapshot(
        "https://example.invalid/mt5",
        "x" * 40,
        {"provider": "mt5"},
    )
    assert status == 401
    assert result == {"accepted": False, "reason": "server_rejected_snapshot"}



def test_post_snapshot_builds_signed_https_request(monkeypatch):
    captured = {}

    class FakeResponse:
        status = 202

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, limit):
            assert limit == 4096
            return b'{"received":true}'

    def accept(request, timeout):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["headers"] = {key.lower(): value for key, value in request.header_items()}
        captured["body"] = request.data
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(sender.urllib.request, "urlopen", accept)
    secret = "s" * 40
    status, result = sender._post_snapshot(
        "https://example.invalid/mt5/snapshot",
        secret,
        {"provider": "mt5", "demo": True},
    )

    assert status == 202
    assert result == {"received": True}
    assert captured["url"] == "https://example.invalid/mt5/snapshot"
    assert captured["method"] == "POST"
    assert captured["timeout"] == 10
    headers = captured["headers"]
    assert headers["content-type"] == "application/json"
    assert headers["cache-control"] == "no-store"
    timestamp = headers["x-controlador-timestamp"]
    nonce = headers["x-controlador-nonce"]
    signature = headers["x-controlador-signature"]
    assert len(nonce) >= 16
    assert signature == sender.snapshot_signature(
        sender.hashlib.sha256(secret.encode("utf-8")).digest(),
        timestamp,
        nonce,
        captured["body"],
    )

def test_main_never_sends_when_readonly_probe_rejects_account(monkeypatch, capsys):
    class RejectedProbe:
        def __init__(self, config):
            assert config.expected_server == "ICMarketsSC-Demo"

        def read_snapshot(self):
            raise sender.MT5ReadOnlyError("A conta não foi confirmada como DEMO.")

    def forbidden_post(*_args, **_kwargs):
        pytest.fail("A cotação não pode ser enviada quando a leitura DEMO falha.")

    monkeypatch.setattr(sender, "ICMarketsMT5ReadOnlyProbe", RejectedProbe)
    monkeypatch.setattr(sender, "_post_snapshot", forbidden_post)
    monkeypatch.setenv("CONTROLADOR_MT5_BRIDGE_SECRET", "x" * 40)
    monkeypatch.setenv("CONTROLADOR_MT5_SNAPSHOT_URL", "https://example.invalid/mt5/snapshot")
    monkeypatch.setattr("sys.argv", ["sender", "--symbol", "EURUSD"])

    assert sender.main() == 1
    output = json.loads(capsys.readouterr().out)
    assert output["sent"] is False
    assert output["execution"] == "DISABLED"
    assert "DEMO" in output["reason"]
