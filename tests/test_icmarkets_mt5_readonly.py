from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from execution.icmarkets_mt5_readonly import (
    ICMarketsMT5ReadOnlyProbe,
    MT5ReadOnlyError,
)


class FakeMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0

    def __init__(self, *, server="ICMarketsSC-Demo", demo=True, connected=True, quote_age=1):
        self.server = server
        self.demo = demo
        self.connected = connected
        self.quote_age = quote_age
        self.calls = []
        self.closed = 0

    def initialize(self, path=None):
        self.calls.append(("initialize", path))
        self.initialized_path = path
        return True

    def terminal_info(self):
        self.calls.append("terminal_info")
        return SimpleNamespace(connected=self.connected)

    def account_info(self):
        self.calls.append("account_info")
        return SimpleNamespace(
            server=self.server,
            trade_mode=self.ACCOUNT_TRADE_MODE_DEMO if self.demo else 1,
            currency="USD",
            balance=10000.0,
            equity=10000.0,
        )

    def symbol_info_tick(self, symbol):
        self.calls.append(("symbol_info_tick", symbol))
        stamp = datetime.now(timezone.utc).timestamp() - self.quote_age
        return SimpleNamespace(bid=1.1, ask=1.1002, time=stamp)

    def shutdown(self):
        self.closed += 1

    def last_error(self):
        return (0, "ok")


def test_read_only_probe_accepts_exact_demo_and_fresh_quote():
    fake = FakeMT5()
    result = ICMarketsMT5ReadOnlyProbe(mt5_module=fake).read_snapshot()
    assert result.demo is True
    assert result.broker_server == "ICMarketsSC-Demo"
    assert result.symbol == "EURUSD"
    assert result.bid < result.ask
    assert fake.closed == 1
    assert not any(call in fake.calls for call in ("order_check", "order_send", "positions_get"))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"server": "ICMarketsSC-Live"},
        {"demo": False},
        {"connected": False},
        {"quote_age": 90},
    ],
)
def test_probe_fails_closed_for_wrong_environment_or_stale_data(kwargs):
    fake = FakeMT5(**kwargs)
    with pytest.raises(MT5ReadOnlyError):
        ICMarketsMT5ReadOnlyProbe(mt5_module=fake).read_snapshot()
    assert fake.closed == 1
    assert not any(call in fake.calls for call in ("order_check", "order_send", "positions_get"))


def test_probe_uses_explicit_terminal_path_when_configured():
    fake = FakeMT5()
    config = __import__(
        "execution.icmarkets_mt5_readonly", fromlist=["ICMarketsReadOnlyConfig"]
    ).ICMarketsReadOnlyConfig(terminal_path=r"C:\\ICMarkets\\terminal64.exe")
    result = ICMarketsMT5ReadOnlyProbe(config=config, mt5_module=fake).read_snapshot()
    assert result.demo is True
    assert fake.initialized_path == r"C:\\ICMarkets\\terminal64.exe"
    assert fake.closed == 1
