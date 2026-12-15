from datetime import datetime, timedelta, timezone
import threading

from data.models import Candle
from execution.icmarkets_mt5_market_data import MT5MarketDataError
from integration.ecosystem_configuration_runtime import ConfiguredEcosystemService


class FakeMarketAdapter:
    def __init__(self, candles=(), *, mode="DEMO", error=None):
        self.candles = tuple(candles)
        self.mode = mode
        self.error = error
        self.fetch_calls = 0

    def get_account_mode(self):
        if self.error:
            raise self.error
        return self.mode

    def fetch_market_data(self, request):
        self.fetch_calls += 1
        return self.candles


def _service(provider, adapter=None):
    service = ConfiguredEcosystemService.__new__(ConfiguredEcosystemService)
    service.execution_provider = provider
    service._market_data_lock = threading.RLock()
    service.mt5_market_adapter = adapter or FakeMarketAdapter()
    return service


def _candles(*, age_seconds=300, count=20, interval_seconds=300):
    now = datetime.now(timezone.utc)
    last = now - timedelta(seconds=age_seconds)
    return tuple(
        Candle(last - timedelta(seconds=interval_seconds * (count - index - 1)), 1, 2, 0.5, 1.5, 10)
        for index in range(count)
    )


def test_simulated_provider_is_never_reported_as_online():
    adapter = FakeMarketAdapter(_candles())
    result = _service("paper", adapter).get_market_connection_status()
    assert result["state"] == "SIMULAÇÃO"
    assert result["source"] == "Origem simulada"
    assert adapter.fetch_calls == 0
    assert result["execution_allowed"] is False
    assert result["real"] == "DESABILITADO"


def test_recent_demo_market_data_reports_online():
    result = _service("ic_markets_mt5_demo", FakeMarketAdapter(_candles())).get_market_connection_status()
    assert result["state"] == "ONLINE"
    assert result["source"] == "IC Markets MT5 DEMO"
    assert result["symbol"] == "EURUSD"
    assert result["last_update"]
    assert result["read_only"] is True
    assert result["execution_allowed"] is False
    assert result["real"] == "DESABILITADO"


def test_connected_but_old_market_data_reports_stale():
    result = _service("ic_markets_mt5_demo", FakeMarketAdapter(_candles(age_seconds=7200, count=1))).get_market_connection_status()
    assert result["state"] == "DESATUALIZADO"
    assert result["last_update"]



def test_recent_m1_data_uses_m1_freshness_and_interval_not_m5_defaults():
    adapter = FakeMarketAdapter(_candles(age_seconds=150, count=3, interval_seconds=60))
    result = _service("ic_markets_mt5_demo", adapter).get_market_connection_status(timeframe="1m")
    assert result["state"] == "ONLINE"
    assert result["data_quality"] == "HEALTHY"


def test_recent_data_with_unclassified_session_gap_is_not_reported_online():
    initial = _candles(age_seconds=300, count=3)
    first = initial[0].timestamp
    candles = (
        initial[0],
        Candle(first + timedelta(minutes=10), 1, 2, 0.5, 1.5, 10),
        Candle(first + timedelta(minutes=15), 1, 2, 0.5, 1.5, 10),
    )
    adapter = FakeMarketAdapter(candles)
    result = _service("ic_markets_mt5_demo", adapter).get_market_connection_status(timeframe="5m")
    assert result["state"] == "ERRO"
    assert result["data_quality"] == "GAP"
    assert result["gap_count"] == 1
    assert "calendário de sessão" in result["message"]


def test_non_demo_account_never_reports_online():
    adapter = FakeMarketAdapter(_candles(), mode="REAL")
    result = _service("ic_markets_mt5_demo", adapter).get_market_connection_status()
    assert result["state"] == "ERRO"
    assert result["last_update"] is None
    assert adapter.fetch_calls == 0


def test_missing_terminal_communication_reports_disconnected():
    adapter = FakeMarketAdapter(error=MT5MarketDataError("terminal MT5 não está conectado"))
    result = _service("ic_markets_mt5_demo", adapter).get_market_connection_status()
    assert result["state"] == "DESCONECTADO"
    assert result["last_update"] is None


def test_empty_provider_response_reports_error_not_online():
    result = _service("ic_markets_mt5_demo", FakeMarketAdapter()).get_market_connection_status()
    assert result["state"] == "ERRO"
    assert result["last_update"] is None


def test_symbol_data_failure_is_error_not_disconnected():
    adapter = FakeMarketAdapter(error=MT5MarketDataError("símbolo não disponível no MT5"))
    result = _service("ic_markets_mt5_demo", adapter).get_market_connection_status()
    assert result["state"] == "ERRO"
