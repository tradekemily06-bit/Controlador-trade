from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest

from analysis.execution_costs import TradeCostBreakdown
from analysis.net_return_robustness import evaluate_cost_adjusted_robustness


VERIFIED_AT = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc).isoformat()


def costs(currency="USD", amount=0.00001):
    return TradeCostBreakdown(
        spread=amount,
        commission=amount,
        slippage=amount,
        swap=0.0,
        financing=0.0,
        conversion=0.0,
        currency=currency,
        source_id="broker-cost-schedule-test",
        verified_at=VERIFIED_AT,
    )


def periods(count, *, prefix, currency="USD"):
    result = []
    for index in range(count):
        result.append({
            "period_id": f"{prefix}-{index}",
            "gross_return": 0.001 if index % 3 else -0.0004,
            "capital_at_risk": 1000.0,
            "costs": costs(currency=currency),
        })
    return result


def selection_sharpe(selection):
    values = [
        item["gross_return"]
        - sum(item["costs"].validated_amounts().values()) / item["capital_at_risk"]
        for item in selection
    ]
    mean = sum(values) / len(values)
    std = math.sqrt(sum((value - mean) ** 2 for value in values) / (len(values) - 1))
    return mean / std


def call(**overrides):
    selection = periods(60, prefix="selection")
    oos = periods(60, prefix="oos")
    args = {
        "selection_periods": selection,
        "out_of_sample_periods": oos,
        "benchmark_net_returns": [0.0001] * 60,
        "benchmark_costs_included": True,
        "selection_trial_sharpes_net": [selection_sharpe(selection)],
        "selected_trial_index": 0,
        "effective_num_trials": 1,
        "num_trials": 1,
        "trade_count": 30,
        "periods_per_year": 252,
        "bootstrap_paths": 0,
    }
    args.update(overrides)
    return evaluate_cost_adjusted_robustness(**args)


def test_costs_are_subtracted_and_stress_costs_are_multiplied():
    result = call()
    first = result["out_of_sample_cost_provenance"][0]

    assert result["cost_status"] == "COST_INPUTS_COMPLETE_CALLER_ASSERTED"
    assert first["net_return"] < first["gross_return"]
    assert first["stress_return"] < first["net_return"]
    assert first["unknown_costs_defaulted_to_zero"] is False
    assert result["execution_authorized"] is False
    assert result["promotion_allowed"] is False


def test_benchmark_without_verified_costs_fails_closed():
    result = call(benchmark_costs_included=False)

    assert result["verdict"] == "INSUFFICIENT"
    assert result["cost_status"] == "BENCHMARK_COSTS_NOT_ATTESTED_NET"
    assert result["promotion_allowed"] is False


def test_unknown_cost_components_are_not_silently_zero_filled():
    incomplete = TradeCostBreakdown(
        spread=0.0,
        commission=0.0,
        slippage=0.0,
        swap=0.0,
        financing=0.0,
        conversion=float("nan"),
        currency="USD",
        source_id="incomplete",
        verified_at=VERIFIED_AT,
    )
    selection = periods(60, prefix="selection")
    selection[0]["costs"] = incomplete

    with pytest.raises(ValueError, match="conversion cost must be finite"):
        call(selection_periods=selection, selection_trial_sharpes_net=[0.0])


def test_mixed_account_currencies_are_rejected():
    selection = periods(60, prefix="selection")
    selection[10]["costs"] = costs(currency="BRL")

    with pytest.raises(ValueError, match="mixes account currencies"):
        call(selection_periods=selection)


def test_json_cost_mapping_is_accepted_with_exact_provenance_fields():
    selection = periods(60, prefix="selection")
    oos = periods(60, prefix="oos")
    selection[0]["costs"] = {
        "spread": 0.00001,
        "commission": 0.00001,
        "slippage": 0.00001,
        "swap": 0.0,
        "financing": 0.0,
        "conversion": 0.0,
        "currency": "USD",
        "source_id": "caller-supplied-source",
        "verified_at": VERIFIED_AT,
    }
    result = call(selection_periods=selection, out_of_sample_periods=oos)
    assert result["cost_status"] == "COST_INPUTS_COMPLETE_CALLER_ASSERTED"
    assert result["selection_cost_provenance"][0]["cost_source_id"] == "caller-supplied-source"


def test_benchmark_must_align_with_oos_periods():
    with pytest.raises(ValueError, match="align one-to-one"):
        call(benchmark_net_returns=[0.001] * 59)
