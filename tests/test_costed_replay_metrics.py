from __future__ import annotations

from types import SimpleNamespace

import pytest

from analysis.costed_replay_metrics import evaluate_costed_backtest_trades
from analysis.position_sizing import InstrumentRiskSpecification
from core.backtest_engine import TradeResult
from core.models import Signal


def _spec():
    return InstrumentRiskSpecification(
        symbol="EURUSD", tick_size=0.0001,
        tick_value_per_lot_account_currency=10.0,
        minimum_quantity=0.01, maximum_quantity=100.0, quantity_step=0.01,
        margin_required_per_lot_account_currency=1000.0,
        account_currency="USD", source_id="broker-contract",
        observed_at="2026-11-28T10:00:00Z",
    )


def _cost(trade_index, *, commission=2.0):
    return {
        "trade_index": trade_index, "quantity": 0.1, "capital_at_risk": 100.0,
        "costs": {
            "spread": 1.0, "commission": commission, "slippage": 0.5,
            "swap": 0.0, "financing": 0.0, "conversion": 0.0,
            "currency": "USD", "source_id": "broker-fee-schedule",
            "verified_at": "2026-11-28T10:00:00Z",
        },
    }


def test_costed_backtest_converts_tick_pnl_and_subtracts_all_costs():
    trades = [
        SimpleNamespace(result=TradeResult.WIN, profit=0.0010, signal=Signal.COMPRA),
        SimpleNamespace(result=TradeResult.LOSS, profit=-0.0005, signal=Signal.VENDA),
    ]
    result = evaluate_costed_backtest_trades(
        trades=trades, instrument_specification=_spec(),
        trade_cost_inputs=[_cost(0), _cost(1)],
    )
    assert result["gross_total_profit_account_currency"] == pytest.approx(5.0)
    assert result["total_cost_account_currency"] == pytest.approx(0.7)
    assert result["net_total_profit_account_currency"] == pytest.approx(4.3)
    assert result["net_wins"] == 1
    assert result["net_losses"] == 1
    assert result["unknown_costs_defaulted_to_zero"] is False
    assert result["execution_authorized"] is False


def test_costed_replay_requires_exactly_one_cost_record_per_resolved_trade():
    trades = [SimpleNamespace(result=TradeResult.WIN, profit=0.001)]
    with pytest.raises(ValueError, match="every resolved trade"):
        evaluate_costed_backtest_trades(
            trades=trades, instrument_specification=_spec(), trade_cost_inputs=[]
        )


def test_costed_replay_rejects_duplicate_or_mixed_currency_cost_inputs():
    trades = [SimpleNamespace(result=TradeResult.WIN, profit=0.001)]
    with pytest.raises(ValueError, match="duplicate"):
        evaluate_costed_backtest_trades(
            trades=trades, instrument_specification=_spec(),
            trade_cost_inputs=[_cost(0), _cost(0)],
        )
    row = _cost(0)
    row["costs"]["currency"] = "EUR"
    with pytest.raises(ValueError, match="same account currency"):
        evaluate_costed_backtest_trades(
            trades=trades, instrument_specification=_spec(), trade_cost_inputs=[row]
        )


def test_ambiguous_and_pending_trades_are_not_misreported_as_resolved():
    trades = [
        SimpleNamespace(result=TradeResult.AMBOS, profit=0.0),
        SimpleNamespace(result=TradeResult.PENDENTE, profit=0.0),
    ]
    result = evaluate_costed_backtest_trades(
        trades=trades, instrument_specification=_spec(), trade_cost_inputs=[]
    )
    assert result["costed_trade_count"] == 0
    assert result["net_total_profit_account_currency"] == 0.0


def test_cost_inputs_must_follow_chronological_trade_order():
    trades = [
        SimpleNamespace(result=TradeResult.WIN, profit=0.001),
        SimpleNamespace(result=TradeResult.LOSS, profit=-0.0005),
    ]
    with pytest.raises(ValueError, match="chronological"):
        evaluate_costed_backtest_trades(
            trades=trades,
            instrument_specification=_spec(),
            trade_cost_inputs=[_cost(1), _cost(0)],
        )
