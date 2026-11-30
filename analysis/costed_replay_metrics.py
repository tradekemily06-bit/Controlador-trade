"""Cost a generated historical backtest using explicit contract and fee evidence.

Gross P/L is converted from price movement using caller-attested tick metadata.
Per-lot costs are explicit and converted to the same account currency. This is
still research-only: it does not model real fills or authenticate the provider.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from analysis.execution_costs import TradeCostBreakdown
from analysis.position_sizing import InstrumentRiskSpecification
from core.backtest_engine import TradeResult


def evaluate_costed_backtest_trades(
    *,
    trades: Sequence[Any],
    instrument_specification: InstrumentRiskSpecification | Mapping[str, Any],
    trade_cost_inputs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    if isinstance(instrument_specification, Mapping):
        instrument_specification = InstrumentRiskSpecification(**dict(instrument_specification))
    if not isinstance(instrument_specification, InstrumentRiskSpecification):
        raise ValueError("complete instrument_specification is required")
    instrument_specification.validate()
    if not isinstance(trades, (list, tuple)):
        raise ValueError("trades must be a sequence")
    if not isinstance(trade_cost_inputs, (list, tuple)):
        raise ValueError("trade_cost_inputs must be a sequence")

    resolved = {
        index: trade for index, trade in enumerate(trades)
        if trade.result in {TradeResult.WIN, TradeResult.LOSS}
    }
    preflight_indexes: set[int] = set()
    previous_trade_index = -1
    for row_index, row in enumerate(trade_cost_inputs):
        if not isinstance(row, Mapping):
            raise ValueError(f"trade_cost_inputs[{row_index}] must be an object")
        trade_index = row.get("trade_index")
        if isinstance(trade_index, bool) or not isinstance(trade_index, int) or trade_index not in resolved:
            raise ValueError(f"trade_cost_inputs[{row_index}].trade_index must reference a resolved trade")
        if trade_index in preflight_indexes:
            raise ValueError("trade_cost_inputs contains duplicate trade_index")
        if trade_index <= previous_trade_index:
            raise ValueError("trade_cost_inputs must be ordered by chronological trade_index")
        previous_trade_index = trade_index
        preflight_indexes.add(trade_index)
    if len(trade_cost_inputs) != len(resolved):
        raise ValueError("one explicit cost input is required for every resolved trade")
    tick_size = float(instrument_specification.tick_size)
    tick_value = float(instrument_specification.tick_value_per_lot_account_currency)
    currency = instrument_specification.account_currency.strip().upper()
    seen: set[int] = set()
    net_values: list[float] = []
    gross_values: list[float] = []
    total_costs = 0.0
    per_trade: list[dict[str, Any]] = []

    for row_index, row in enumerate(trade_cost_inputs):
        if not isinstance(row, Mapping):
            raise ValueError(f"trade_cost_inputs[{row_index}] must be an object")
        trade_index = row.get("trade_index")
        if isinstance(trade_index, bool) or not isinstance(trade_index, int) or trade_index not in resolved:
            raise ValueError(f"trade_cost_inputs[{row_index}].trade_index must reference a resolved trade")
        if trade_index in seen:
            raise ValueError("trade_cost_inputs contains duplicate trade_index")
        seen.add(trade_index)
        quantity = row.get("quantity")
        capital = row.get("capital_at_risk")
        for field, value in (("quantity", quantity), ("capital_at_risk", capital)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) <= 0:
                raise ValueError(f"trade_cost_inputs[{row_index}].{field} must be finite and positive")
        costs = row.get("costs")
        if isinstance(costs, Mapping):
            required = {"spread", "commission", "slippage", "swap", "financing", "conversion", "currency", "source_id", "verified_at"}
            if set(costs) != required:
                raise ValueError(f"trade_cost_inputs[{row_index}].costs must contain the exact cost/provenance fields")
            costs = TradeCostBreakdown(**dict(costs))
        if not isinstance(costs, TradeCostBreakdown):
            raise ValueError(f"trade_cost_inputs[{row_index}].costs must be a complete TradeCostBreakdown")
        amounts = costs.validated_amounts()
        if costs.currency.strip().upper() != currency:
            raise ValueError("trade costs and instrument specification must use the same account currency")
        trade = resolved[trade_index]
        gross_per_lot = (float(trade.profit) / tick_size) * tick_value
        gross = gross_per_lot * float(quantity)
        cost_per_lot = math.fsum(amounts.values())
        cost_total = cost_per_lot * float(quantity)
        net = gross - cost_total
        if not all(math.isfinite(value) for value in (gross, cost_total, net)):
            raise ValueError("costed trade result must be finite")
        net_values.append(net)
        gross_values.append(gross)
        total_costs += cost_total
        per_trade.append({
            "trade_index": trade_index,
            "gross_profit_loss_account_currency": gross,
            "cost_total_account_currency": cost_total,
            "net_profit_loss_account_currency": net,
            "capital_at_risk_account_currency": float(capital),
            "net_return": net / float(capital),
            "quantity": float(quantity),
            "currency": currency,
            "cost_source_id": costs.source_id,
            "cost_verified_at": costs.verified_at,
        })

    if seen != set(resolved):
        raise ValueError("cost inputs must cover every resolved trade exactly once")
    positive = math.fsum(value for value in net_values if value > 0)
    negative = math.fsum(abs(value) for value in net_values if value < 0)
    equity = 0.0
    peak = 0.0
    max_drawdown = 0.0
    for value in net_values:
        equity += value
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
    count = len(net_values)
    profit_factor: float | str = positive / negative if negative else ("UNDEFINED_NO_LOSSES" if positive else 0.0)
    return {
        "cost_status": "COMPLETE_COST_INPUTS_CALLER_ATTESTED" if count else "NO_RESOLVED_TRADES",
        "costed_trade_count": count,
        "ambiguous_trade_count": sum(trade.result == TradeResult.AMBOS for trade in trades),
        "pending_trade_count": sum(trade.result == TradeResult.PENDENTE for trade in trades),
        "unresolved_trades_excluded_from_net_metrics": True,
        "gross_total_profit_account_currency": math.fsum(gross_values),
        "total_cost_account_currency": total_costs,
        "net_total_profit_account_currency": math.fsum(net_values),
        "net_wins": sum(value > 0 for value in net_values),
        "net_losses": sum(value < 0 for value in net_values),
        "net_breakeven": sum(value == 0 for value in net_values),
        "net_win_rate_percent": (sum(value > 0 for value in net_values) / count * 100.0) if count else 0.0,
        "net_profit_factor": profit_factor,
        "net_max_drawdown_account_currency": max_drawdown,
        "account_currency": currency,
        "trade_cost_provenance_status": "CALLER_ATTESTED_NOT_INDEPENDENTLY_VERIFIED",
        "unknown_costs_defaulted_to_zero": False,
        "costed_trades": per_trade,
        "research_only": True,
        "execution_authorized": False,
        "promotion_allowed": False,
        "limitations": [
            "Gross P/L conversion assumes constant tick value and caller-supplied provider quantity units.",
            "Instrument metadata, quantities, capital-at-risk and cost provenance are not independently authenticated.",
            "This OHLCV replay does not model bid/ask fill mechanics, queue position, partial fills, financing timing or actual stop execution.",
        ],
    }
