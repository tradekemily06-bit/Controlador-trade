from __future__ import annotations

import pytest

from analysis.forecast_calibration import evaluate_forecast_calibration


def _row(index: int, probability: float = 0.7, outcome: int = 1):
    return {
        "forecast_id": f"forecast-{index}",
        "probability": probability,
        "outcome": outcome,
        "forecast_created_at": "2026-11-28T10:00:00Z",
        "outcome_observed_at": "2026-11-28T10:05:00Z",
        "outcome_source_id": "broker-reconciliation-adapter",
        "outcome_verified_at": "2026-11-28T10:06:00Z",
        "cost_status": "ALL_COSTS_RECONCILED",
    }


def test_calibration_report_scores_forecasts_without_claiming_model_calibrated():
    rows = [_row(i, 0.8, 1 if i % 5 else 0) for i in range(60)]
    result = evaluate_forecast_calibration(
        forecasts=rows,
        outcome_basis="NET_PROFIT_AFTER_ALL_COSTS",
    )

    assert result["status"] == "DESCRIPTIVE_SAMPLE_AVAILABLE"
    assert result["sample_count"] == 60
    assert 0 <= result["brier_score"] <= 1
    assert result["log_loss"] >= 0
    assert result["expected_calibration_error"] >= 0
    assert result["calibrated_probability_model_established"] is False
    assert result["promotion_allowed"] is False
    assert result["execution_authorized"] is False


def test_small_sample_is_explicitly_insufficient():
    result = evaluate_forecast_calibration(
        forecasts=[_row(i) for i in range(29)],
        outcome_basis="DIRECTIONAL_HIT",
    )
    assert result["status"] == "INSUFFICIENT_CALIBRATION_SAMPLE"


@pytest.mark.parametrize("probability", [-0.01, 1.01, float("nan"), float("inf"), True])
def test_invalid_probabilities_are_rejected(probability):
    with pytest.raises(ValueError):
        evaluate_forecast_calibration(
            forecasts=[_row(1, probability)],
            outcome_basis="DIRECTIONAL_HIT",
        )


def test_duplicate_forecasts_and_non_chronological_outcomes_are_rejected():
    duplicate = _row(1)
    with pytest.raises(ValueError, match="unique"):
        evaluate_forecast_calibration(
            forecasts=[duplicate, duplicate],
            outcome_basis="DIRECTIONAL_HIT",
        )

    bad = _row(2)
    bad["outcome_observed_at"] = "2026-11-28T09:59:00Z"
    with pytest.raises(ValueError, match="after its forecast"):
        evaluate_forecast_calibration(
            forecasts=[bad],
            outcome_basis="DIRECTIONAL_HIT",
        )


def test_net_profit_calibration_requires_explicit_all_costs_reconciled():
    row = _row(1)
    row["cost_status"] = "COSTS_UNKNOWN"
    with pytest.raises(ValueError, match="ALL_COSTS_RECONCILED"):
        evaluate_forecast_calibration(
            forecasts=[row],
            outcome_basis="NET_PROFIT_AFTER_ALL_COSTS",
        )


def test_outcome_verification_cannot_precede_observed_outcome():
    row = _row(3)
    row["outcome_verified_at"] = "2026-11-28T10:04:00Z"
    with pytest.raises(ValueError, match="verification cannot precede"):
        evaluate_forecast_calibration(
            forecasts=[row],
            outcome_basis="DIRECTIONAL_HIT",
        )
