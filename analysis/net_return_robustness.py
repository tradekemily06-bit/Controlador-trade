"""Connect explicit transaction-cost evidence to out-of-sample robustness tests.

Every strategy and selection period must carry a complete cost breakdown in the
same account currency as capital_at_risk. Unknown costs are rejected, not
zero-filled. The benchmark must be independently supplied and explicitly
attested as net of its own costs. This module is research-only.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from analysis.execution_costs import TradeCostBreakdown
from analysis.strategy_robustness import evaluate_strategy_robustness


def _net_period_returns(
    periods: Sequence[Mapping[str, Any]],
    *,
    stress_multiplier: float,
    field: str,
) -> tuple[list[float], list[float], list[dict[str, Any]]]:
    if not isinstance(periods, (list, tuple)) or not periods:
        raise ValueError(f"{field} must be a non-empty sequence")
    net: list[float] = []
    stressed: list[float] = []
    provenance: list[dict[str, Any]] = []
    currency: str | None = None
    for index, period in enumerate(periods):
        if not isinstance(period, Mapping):
            raise ValueError(f"{field}[{index}] must be an object")
        gross = period.get("gross_return")
        capital = period.get("capital_at_risk")
        if isinstance(gross, bool) or not isinstance(gross, (int, float)) or not math.isfinite(float(gross)) or float(gross) <= -1.0:
            raise ValueError(f"{field}[{index}].gross_return must be finite and greater than -100%")
        if isinstance(capital, bool) or not isinstance(capital, (int, float)) or not math.isfinite(float(capital)) or float(capital) <= 0:
            raise ValueError(f"{field}[{index}].capital_at_risk must be finite and positive")
        costs = period.get("costs")
        if isinstance(costs, Mapping):
            required_cost_keys = {
                "spread", "commission", "slippage", "swap", "financing",
                "conversion", "currency", "source_id", "verified_at",
            }
            if set(costs) != required_cost_keys:
                raise ValueError(f"{field}[{index}].costs must provide exactly the required cost and provenance fields")
            costs = TradeCostBreakdown(**dict(costs))
        if not isinstance(costs, TradeCostBreakdown):
            raise ValueError(f"{field}[{index}].costs must be a complete TradeCostBreakdown or its exact mapping")
        amounts = costs.validated_amounts()
        current_currency = costs.currency.strip().upper()
        if currency is None:
            currency = current_currency
        elif currency != current_currency:
            raise ValueError(f"{field} mixes account currencies; convert all costs and capital first")
        total_cost = math.fsum(amounts.values())
        gross_value = float(gross)
        capital_value = float(capital)
        net_return = gross_value - total_cost / capital_value
        stress_return = gross_value - total_cost * stress_multiplier / capital_value
        if not math.isfinite(net_return) or not math.isfinite(stress_return) or net_return <= -1.0 or stress_return <= -1.0:
            raise ValueError(f"{field}[{index}] net/stress return is invalid or at/below -100%")
        net.append(net_return)
        stressed.append(stress_return)
        provenance.append({
            "period_id": str(period.get("period_id", index)),
            "currency": current_currency,
            "gross_return": gross_value,
            "capital_at_risk": capital_value,
            "costs": amounts,
            "total_cost": total_cost,
            "net_return": net_return,
            "stress_return": stress_return,
            "cost_source_id": costs.source_id,
            "cost_verified_at": costs.verified_at,
            "unknown_costs_defaulted_to_zero": False,
        })
    return net, stressed, provenance


def evaluate_cost_adjusted_robustness(
    *,
    selection_periods: Sequence[Mapping[str, Any]],
    out_of_sample_periods: Sequence[Mapping[str, Any]],
    benchmark_net_returns: Sequence[float],
    benchmark_costs_included: bool,
    selection_trial_sharpes_net: Sequence[float],
    selected_trial_index: int,
    effective_num_trials: int,
    num_trials: int,
    trade_count: int,
    periods_per_year: int,
    stress_cost_multiplier: float = 2.0,
    bootstrap_paths: int = 500,
    block_size: int = 10,
    seed: int = 42,
) -> dict[str, Any]:
    """Evaluate caller-attested complete-cost net returns; never promotes or authorizes a strategy."""
    if benchmark_costs_included is not True:
        return {
            "verdict": "INSUFFICIENT",
            "promotion_allowed": False,
            "execution_authorized": False,
            "reasons": ["Benchmark must be explicitly verified as net of its own transaction costs."],
            "cost_status": "BENCHMARK_COSTS_NOT_ATTESTED_NET",
        }
    if isinstance(stress_cost_multiplier, bool) or not isinstance(stress_cost_multiplier, (int, float)) or not math.isfinite(float(stress_cost_multiplier)) or float(stress_cost_multiplier) < 2.0:
        raise ValueError("stress_cost_multiplier must be finite and at least 2.0")

    selection_net, _, selection_provenance = _net_period_returns(
        selection_periods, stress_multiplier=float(stress_cost_multiplier), field="selection_periods"
    )
    oos_net, oos_stress, oos_provenance = _net_period_returns(
        out_of_sample_periods, stress_multiplier=float(stress_cost_multiplier), field="out_of_sample_periods"
    )
    benchmark = list(benchmark_net_returns)
    if len(benchmark) != len(oos_net):
        raise ValueError("benchmark_net_returns must align one-to-one with out-of-sample periods")
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(float(value)) or float(value) <= -1.0
        for value in benchmark
    ):
        raise ValueError("benchmark_net_returns must contain finite net returns greater than -100%")

    result = evaluate_strategy_robustness(
        oos_net,
        benchmark_returns=benchmark,
        stress_returns=oos_stress,
        selection_returns=selection_net,
        selection_trial_sharpes=selection_trial_sharpes_net,
        selected_trial_index=selected_trial_index,
        effective_num_trials=effective_num_trials,
        trade_count=trade_count,
        stress_cost_multiplier=float(stress_cost_multiplier),
        num_trials=num_trials,
        periods_per_year=periods_per_year,
        out_of_sample=True,
        costs_included=True,
        bootstrap_paths=bootstrap_paths,
        block_size=block_size,
        seed=seed,
    )
    result["cost_status"] = "COST_INPUTS_COMPLETE_CALLER_ASSERTED"
    result["benchmark_cost_status"] = "CALLER_ATTESTED_NET_NOT_INDEPENDENTLY_VERIFIED"
    result["selection_cost_provenance"] = selection_provenance
    result["out_of_sample_cost_provenance"] = oos_provenance
    result["stress_cost_multiplier"] = float(stress_cost_multiplier)
    result["research_limitations"] = [
        "Benchmark cost completeness is caller-attested and not independently verified by this adapter.",
        "Cost inputs and source identifiers are caller-supplied; this adapter does not independently authenticate the broker or cost feed.",
        "The caller must ensure selection_trial_sharpes_net were computed from the same net selection returns.",
        "Period-level cost allocation and capital_at_risk must reflect actual instrument units, contract size, account currency conversion and holding duration.",
        "The result is statistical research only; it cannot establish future profitability or authorize trading.",
    ]
    result["promotion_allowed"] = False
    result["execution_authorized"] = False
    return result
