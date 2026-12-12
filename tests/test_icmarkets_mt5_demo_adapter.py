from pathlib import Path
from types import SimpleNamespace

from core.models import Signal
from execution.icmarkets_mt5_demo_adapter import (
    ICMarketsMT5DemoAdapter,
    ICMarketsMT5RealAdapter,
)
from execution.ports import ExecutionMode, ExecutionRequest
from execution.default_registry import build_ic_markets_mt5_demo_gateway


class ReadOnlyFakeMT5:
    ACCOUNT_TRADE_MODE_DEMO = 2
    ACCOUNT_TRADE_MODE_REAL = 0
    DEAL_ENTRY_OUT = 1
    DEAL_ENTRY_OUT_BY = 2
    ORDER_STATE_CANCELED = 4
    ORDER_STATE_REJECTED = 5
    ORDER_STATE_EXPIRED = 6
    POSITION_TYPE_BUY = 0

    def __init__(self, mode=2):
        self.mode = mode
        self.calls = []

    def initialize(self):
        self.calls.append("initialize")
        return True

    def shutdown(self):
        self.calls.append("shutdown")

    def account_info(self):
        self.calls.append("account_info")
        return SimpleNamespace(
            trade_mode=self.mode, balance=1000.0, equity=1015.0, profit=15.0
        )

    def history_deals_get(self, *args, **kwargs):
        self.calls.append("history_deals_get")
        if kwargs.get("ticket") == 123:
            return (SimpleNamespace(ticket=123, profit=4.0),)
        return (
            SimpleNamespace(entry=self.DEAL_ENTRY_OUT, profit=8.0),
            SimpleNamespace(entry=self.DEAL_ENTRY_OUT, profit=-3.0),
        )

    def history_orders_get(self, *args, **kwargs):
        self.calls.append("history_orders_get")
        return ()

    def positions_get(self):
        self.calls.append("positions_get")
        return (
            SimpleNamespace(
                type=self.POSITION_TYPE_BUY,
                volume=0.10,
                price_current=100.0,
            ),
        )

    def order_send(self, *_args, **_kwargs):
        raise AssertionError("order_send must never be called in read-only mode")

    def order_check(self, *_args, **_kwargs):
        raise AssertionError("order_check must never be called by adapter execution")

    def last_error(self):
        return (0, "ok")


def request(mode=ExecutionMode.DEMO, signal=Signal.COMPRA):
    return ExecutionRequest(
        symbol="EURUSD",
        signal=signal,
        amount=0.01,
        duration_seconds=60,
        mode=mode,
        request_id="read-only-test",
    )


def test_demo_execute_is_blocked_before_any_mt5_access():
    mt5 = ReadOnlyFakeMT5()
    result = ICMarketsMT5DemoAdapter(mt5_module=mt5).execute(request())
    assert result.accepted is False
    assert "somente leitura" in result.message
    assert mt5.calls == ["initialize", "account_info", "shutdown"]


def test_demo_close_position_is_blocked_before_any_mt5_access():
    mt5 = ReadOnlyFakeMT5()
    result = ICMarketsMT5DemoAdapter(mt5_module=mt5).close_position("123")
    assert result.accepted is False
    assert "somente leitura" in result.message
    assert mt5.calls == []


def test_real_execute_is_explicitly_blocked_before_any_mt5_access():
    mt5 = ReadOnlyFakeMT5(mode=0)
    result = ICMarketsMT5RealAdapter(mt5_module=mt5).execute(
        request(mode=ExecutionMode.REAL)
    )
    assert result.accepted is False
    assert "REAL está desabilitada" in result.message
    assert mt5.calls == []


def test_real_close_is_blocked_before_any_mt5_access():
    mt5 = ReadOnlyFakeMT5(mode=0)
    result = ICMarketsMT5RealAdapter(mt5_module=mt5).close_position("123")
    assert result.accepted is False
    assert mt5.calls == []


def test_demo_account_read_and_positions_history_still_work():
    mt5 = ReadOnlyFakeMT5()
    state = ICMarketsMT5DemoAdapter(mt5_module=mt5).read_operational_state()
    assert state.balance == 1000.0
    assert state.equity == 1015.0
    assert state.open_positions == 1
    assert state.gross_position_volume == 0.10
    assert "account_info" in mt5.calls
    assert "history_deals_get" in mt5.calls
    assert "positions_get" in mt5.calls
    assert "shutdown" in mt5.calls


def test_demo_order_reconciliation_remains_read_only():
    mt5 = ReadOnlyFakeMT5()
    observation = ICMarketsMT5DemoAdapter(mt5_module=mt5).query_order("123")
    assert observation.status.value == "EXECUTED"
    assert "history_deals_get" in mt5.calls
    assert "order_send" not in mt5.calls


def test_demo_availability_check_remains_read_only():
    mt5 = ReadOnlyFakeMT5()
    assert ICMarketsMT5DemoAdapter(mt5_module=mt5).is_available() is True
    assert "account_info" in mt5.calls
    assert "order_send" not in mt5.calls


def test_real_adapter_only_recognizes_real_account_for_readiness():
    mt5 = ReadOnlyFakeMT5(mode=0)
    assert ICMarketsMT5RealAdapter(mt5_module=mt5).is_available() is True
    assert "account_info" in mt5.calls


def test_real_adapter_never_reports_available_even_with_real_account():
    mt5 = ReadOnlyFakeMT5(mode=0)
    assert ICMarketsMT5RealAdapter(mt5_module=mt5).is_available() is False
    assert mt5.calls == []


def test_registered_demo_gateway_cannot_dispatch_an_order():
    mt5 = ReadOnlyFakeMT5()
    gateway = build_ic_markets_mt5_demo_gateway(mt5_module=mt5)
    result = gateway.execute("gateway-read-only-test", request())
    assert result.accepted is False
    assert "somente leitura" in result.message
    assert mt5.calls == []
