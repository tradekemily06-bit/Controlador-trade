"""Evaluate historical probability forecasts without inventing probabilities.

This is a descriptive, research-only calibration report. Outcomes and their
provenance are caller-attested; the evaluator does not authenticate brokers,
fills, or net P/L and never promotes a strategy.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Mapping, Sequence


def _aware_timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be ISO-8601 text")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be valid ISO-8601 text") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed


def _wilson_interval(successes: int, count: int, z: float = 1.96) -> tuple[float, float]:
    if count <= 0:
        return (0.0, 1.0)
    proportion = successes / count
    denominator = 1.0 + z * z / count
    center = (proportion + z * z / (2.0 * count)) / denominator
    radius = z * math.sqrt(
        proportion * (1.0 - proportion) / count + z * z / (4.0 * count * count)
    ) / denominator
    return (max(0.0, center - radius), min(1.0, center + radius))


def evaluate_forecast_calibration(
    *,
    forecasts: Sequence[Mapping[str, Any]],
    outcome_basis: str,
    minimum_samples: int = 60,
    bins: int = 10,
) -> dict[str, Any]:
    """Measure forecast calibration against later binary outcomes.

    Each row requires a unique forecast ID, probability, binary outcome,
    forecast/outcome timestamps and explicit source provenance. For financial
    use, callers must set outcome_basis to NET_PROFIT_AFTER_ALL_COSTS and
    provide authenticated/reconciled outcomes outside this evaluator.
    """
    if not isinstance(forecasts, (list, tuple)) or not forecasts:
        raise ValueError("forecasts must be a non-empty sequence")
    if isinstance(minimum_samples, bool) or not isinstance(minimum_samples, int) or minimum_samples < 30:
        raise ValueError("minimum_samples must be an integer >= 30")
    if isinstance(bins, bool) or not isinstance(bins, int) or not 2 <= bins <= 20:
        raise ValueError("bins must be an integer from 2 to 20")
    if outcome_basis not in {"NET_PROFIT_AFTER_ALL_COSTS", "DIRECTIONAL_HIT"}:
        raise ValueError("outcome_basis must be explicit and supported")

    normalized: list[tuple[float, int]] = []
    seen: set[str] = set()
    source_ids: set[str] = set()
    for index, row in enumerate(forecasts):
        if not isinstance(row, Mapping):
            raise ValueError(f"forecasts[{index}] must be an object")
        forecast_id = row.get("forecast_id")
        if not isinstance(forecast_id, str) or not forecast_id.strip() or forecast_id in seen:
            raise ValueError(f"forecasts[{index}].forecast_id must be unique non-empty text")
        seen.add(forecast_id)
        probability = row.get("probability")
        outcome = row.get("outcome")
        if isinstance(probability, bool) or not isinstance(probability, (int, float)):
            raise ValueError(f"forecasts[{index}].probability must be numeric")
        probability = float(probability)
        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            raise ValueError(f"forecasts[{index}].probability must be between 0 and 1")
        if isinstance(outcome, bool):
            outcome_value = int(outcome)
        elif isinstance(outcome, int) and outcome in (0, 1):
            outcome_value = outcome
        else:
            raise ValueError(f"forecasts[{index}].outcome must be binary 0 or 1")
        forecast_at = _aware_timestamp(row.get("forecast_created_at"), f"forecasts[{index}].forecast_created_at")
        outcome_at = _aware_timestamp(row.get("outcome_observed_at"), f"forecasts[{index}].outcome_observed_at")
        if outcome_at <= forecast_at:
            raise ValueError(f"forecasts[{index}] outcome must occur after its forecast")
        source_id = row.get("outcome_source_id")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError(f"forecasts[{index}].outcome_source_id is required")
        verified_at = _aware_timestamp(
            row.get("outcome_verified_at"), f"forecasts[{index}].outcome_verified_at"
        )
        if verified_at < outcome_at:
            raise ValueError(
                f"forecasts[{index}] outcome verification cannot precede the observed outcome"
            )
        if outcome_basis == "NET_PROFIT_AFTER_ALL_COSTS":
            cost_status = row.get("cost_status")
            if cost_status != "ALL_COSTS_RECONCILED":
                raise ValueError(
                    f"forecasts[{index}] requires cost_status=ALL_COSTS_RECONCILED for net-profit outcomes"
                )
        source_ids.add(source_id.strip())
        normalized.append((probability, outcome_value))

    count = len(normalized)
    epsilon = 1e-15
    brier = math.fsum((probability - outcome) ** 2 for probability, outcome in normalized) / count
    log_loss = -math.fsum(
        outcome * math.log(max(epsilon, probability))
        + (1 - outcome) * math.log(max(epsilon, 1.0 - probability))
        for probability, outcome in normalized
    ) / count

    reliability = []
    absolute_calibration_error = 0.0
    for bin_index in range(bins):
        lower = bin_index / bins
        upper = (bin_index + 1) / bins
        members = [
            (probability, outcome)
            for probability, outcome in normalized
            if lower <= probability < upper or (bin_index == bins - 1 and probability == 1.0)
        ]
        if not members:
            continue
        member_count = len(members)
        mean_probability = math.fsum(item[0] for item in members) / member_count
        observed_rate = math.fsum(item[1] for item in members) / member_count
        low, high = _wilson_interval(sum(item[1] for item in members), member_count)
        absolute_calibration_error += member_count / count * abs(mean_probability - observed_rate)
        reliability.append({
            "bin": bin_index,
            "lower_inclusive": lower,
            "upper_exclusive": 1.0 if bin_index == bins - 1 else upper,
            "count": member_count,
            "mean_forecast_probability": mean_probability,
            "observed_outcome_rate": observed_rate,
            "observed_rate_wilson_95": [low, high],
        })

    sufficient = count >= minimum_samples
    return {
        "status": "DESCRIPTIVE_SAMPLE_AVAILABLE" if sufficient else "INSUFFICIENT_CALIBRATION_SAMPLE",
        "sample_count": count,
        "minimum_samples": minimum_samples,
        "outcome_basis": outcome_basis,
        "brier_score": brier,
        "log_loss": log_loss,
        "expected_calibration_error": absolute_calibration_error,
        "reliability_bins": reliability,
        "outcome_source_count": len(source_ids),
        "provenance_status": "CALLER_ATTESTED_NOT_INDEPENDENTLY_AUTHENTICATED",
        "calibrated_probability_model_established": False,
        "promotion_allowed": False,
        "execution_authorized": False,
        "limitations": [
            "This report evaluates supplied forecasts; it does not generate or calibrate probabilities.",
            "Outcome source identity, reconciliation, fills and cost completeness are caller-attested, not independently authenticated.",
            "Directional hit rate is not probability of net profit; use NET_PROFIT_AFTER_ALL_COSTS only with reconciled net outcomes.",
            "A sufficient sample count is necessary but not sufficient for deployment; temporal holdout, regime analysis, drift monitoring and independent review remain required.",
        ],
    }
