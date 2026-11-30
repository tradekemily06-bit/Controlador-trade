from __future__ import annotations

from integration.standalone_market_analysis import (
    _closed_candle_attestation,
    _verified_provider_health,
)
from data.models import Candle
from datetime import datetime, timedelta, timezone


def _registry(status="CONNECTED", *, selected=True, read_only=True, execution_authorized=False):
    return {
        "providers": [{
            "provider_id": "ctrader_demo",
            "status": status,
            "selected": selected,
            "read_only": read_only,
            "execution_authorized": execution_authorized,
        }]
    }


def test_selected_read_only_provider_requires_recent_connected_heartbeat():
    verified, health = _verified_provider_health(
        lambda: _registry(), "ctrader_demo"
    )
    assert verified is True
    assert health == {
        "status": "CONNECTED",
        "provider_id": "ctrader_demo",
        "read_only": True,
        "heartbeat_verified": True,
    }


def test_registered_but_stale_or_disconnected_provider_is_not_verified():
    for status in ("REGISTERED_NOT_TESTED", "DISCONNECTED", "HEARTBEAT_STALE_OR_UNVERIFIED", "STATUS_ERROR"):
        verified, health = _verified_provider_health(
            lambda status=status: _registry(status), "ctrader_demo"
        )
        assert verified is False
        assert health["status"] == status


def test_unselected_or_execution_capable_provider_is_not_verified():
    assert _verified_provider_health(
        lambda: _registry(selected=False), "ctrader_demo"
    )[0] is False
    assert _verified_provider_health(
        lambda: _registry(execution_authorized=True), "ctrader_demo"
    )[0] is False


def test_provider_status_errors_fail_closed():
    def fail():
        raise RuntimeError("provider status unavailable")

    verified, health = _verified_provider_health(fail, "ctrader_demo")
    assert verified is False
    assert health["status"] == "STATUS_ERROR"


def test_intraday_candle_is_closed_only_after_full_interval_before_receipt():
    opened = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
    candle = Candle(opened, 100, 101, 99, 100, 10)
    received_after_close = opened + timedelta(minutes=5, seconds=2)
    closed = _closed_candle_attestation([candle], "5m", received_after_close)
    assert closed["closed"] is True
    assert closed["reason"] == "CLOSED_INTERVAL_ELAPSED"

    received_before_close = opened + timedelta(minutes=4, seconds=59)
    open_result = _closed_candle_attestation([candle], "5m", received_before_close)
    assert open_result["closed"] is False
    assert open_result["reason"] == "CURRENT_CANDLE_STILL_OPEN"


def test_daily_and_weekly_candles_require_provider_session_calendar_attestation():
    opened = datetime(2026, 11, 23, 0, 0, tzinfo=timezone.utc)
    candle = Candle(opened, 100, 101, 99, 100, 10)
    received = opened + timedelta(days=8)
    for timeframe in ("1d", "1w"):
        result = _closed_candle_attestation([candle], timeframe, received)
        assert result["closed"] is False
        assert result["reason"] == "SESSION_CALENDAR_ATTESTATION_REQUIRED"


def test_candle_close_attestation_fails_closed_for_naive_or_missing_timestamps():
    candle = Candle(datetime(2026, 11, 30, 15, 0), 100, 101, 99, 100, 10)
    received = datetime(2026, 11, 30, 15, 10, tzinfo=timezone.utc)
    result = _closed_candle_attestation([candle], "5m", received)
    assert result["closed"] is False
    assert result["reason"] == "CANDLE_TIMESTAMP_UNVERIFIED"
    assert _closed_candle_attestation([], "5m", received)["closed"] is False
