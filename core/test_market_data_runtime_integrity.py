import pytest
from datetime import datetime, timedelta, timezone

from core.p122_broker_market_data import BrokerMarketDataSnapshot
from core.p23_market_data_integrity import MarketDataHealth
from core.market_data_runtime_integrity import MarketDataRuntimeIntegrity
from data.models import Candle


def snapshot(timeframe: str = "5m", minutes: tuple[int, ...] = (0, 5, 10)) -> BrokerMarketDataSnapshot:
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candles = tuple(Candle(base + timedelta(minutes=i), 100, 101, 99, 100, 1) for i in minutes)
    return BrokerMarketDataSnapshot("EURUSD", timeframe, candles, "IC_MARKETS_MT5_DEMO", base + timedelta(minutes=10))


def test_healthy_snapshot_is_safe_for_analysis():
    report = MarketDataRuntimeIntegrity().assess(snapshot(), now=datetime(2026, 1, 1, 0, 15, tzinfo=timezone.utc))
    assert report.health is MarketDataHealth.HEALTHY
    assert report.safe_for_analysis is True
    assert report.to_dict()["source"] == "IC_MARKETS_MT5_DEMO"


def test_gap_snapshot_is_not_safe_for_analysis():
    report = MarketDataRuntimeIntegrity().assess(
        snapshot(minutes=(0, 10)),
        now=datetime(2026, 1, 1, 0, 15, tzinfo=timezone.utc),
    )
    assert report.health is MarketDataHealth.GAP
    assert report.safe_for_analysis is False
    assert report.gap_count == 1


def test_unknown_timeframe_is_not_safe_for_analysis():
    report = MarketDataRuntimeIntegrity().assess(
        snapshot(timeframe="unknown"),
        now=datetime(2026, 1, 1, 0, 15, tzinfo=timezone.utc),
    )
    assert report.health is MarketDataHealth.UNKNOWN
    assert report.safe_for_analysis is False


def test_weekly_timeframe_uses_its_own_interval_and_alias():
    base = datetime(2026, 1, 5, tzinfo=timezone.utc)
    candles = tuple(
        Candle(base + timedelta(weeks=i), 100, 101, 99, 100, 1)
        for i in range(2)
    )
    for timeframe in ("1w", "W1"):
        weekly = BrokerMarketDataSnapshot(
            "EURUSD", timeframe, candles, "TEST_PROVIDER",
            base + timedelta(weeks=2),
        )
        report = MarketDataRuntimeIntegrity().assess(
            weekly, now=base + timedelta(weeks=2)
        )
        assert report.health is MarketDataHealth.HEALTHY
        assert report.safe_for_analysis is True


def test_ten_minute_timeframe_is_not_treated_as_unknown():
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candles = tuple(
        Candle(base + timedelta(minutes=10 * i), 100, 101, 99, 100, 1)
        for i in range(2)
    )
    report = MarketDataRuntimeIntegrity().assess(
        BrokerMarketDataSnapshot("EURUSD", "M10", candles, "TEST_PROVIDER", base + timedelta(minutes=20)),
        now=base + timedelta(minutes=20),
    )
    assert report.health is MarketDataHealth.HEALTHY


def test_m1_and_m5_keep_independent_candle_intervals():
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    integrity = MarketDataRuntimeIntegrity()
    for timeframe, minutes, now in (
        ("M1", (0, 1, 2), 3),
        ("M5", (0, 5, 10), 15),
    ):
        candles = tuple(
            Candle(base + timedelta(minutes=value), 100, 101, 99, 100, 1)
            for value in minutes
        )
        report = integrity.assess(
            BrokerMarketDataSnapshot(
                "EURUSD", timeframe, candles, "TEST_PROVIDER",
                base + timedelta(minutes=minutes[-1]),
            ),
            now=base + timedelta(minutes=now),
        )
        assert report.health is MarketDataHealth.HEALTHY



def test_runtime_integrity_rejects_naive_current_time():
    with pytest.raises(ValueError, match="fuso"):
        MarketDataRuntimeIntegrity().assess(
            snapshot(),
            now=datetime(2026, 1, 1, 0, 15),
        )


@pytest.mark.parametrize("interval", [0, -1, True, 1.5, "300"])
def test_runtime_integrity_rejects_invalid_explicit_interval(interval):
    with pytest.raises(ValueError, match="inteiro positivo"):
        MarketDataRuntimeIntegrity().assess(
            snapshot(),
            now=datetime(2026, 1, 1, 0, 15, tzinfo=timezone.utc),
            expected_interval_seconds=interval,
        )
