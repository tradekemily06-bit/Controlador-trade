"""Fail-closed, research-only position sizing from explicit instrument metadata.

The specification and cost inputs are caller-attested. This module does not
authenticate a broker feed, infer contract terms, or authorize execution.
Unknown contract, conversion, stop, cost, or margin inputs are rejected.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_DOWN
import math
from typing import Any, Mapping


@dataclass(frozen=True)
class InstrumentRiskSpecification:
    symbol: str
    tick_size: float
    tick_value_per_lot_account_currency: float
    minimum_quantity: float
    maximum_quantity: float
    quantity_step: float
    margin_required_per_lot_account_currency: float
    account_currency: str
    source_id: str
    observed_at: str

    def validate(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("instrument symbol is required")
        if not isinstance(self.account_currency, str) or not self.account_currency.strip():
            raise ValueError("account_currency is required")
        if not isinstance(self.source_id, str) or not self.source_id.strip():
            raise ValueError("instrument specification source_id is required")
        _aware_timestamp(self.observed_at, "instrument observed_at")
        for name in (
            "tick_size", "tick_value_per_lot_account_currency",
            "minimum_quantity", "maximum_quantity", "quantity_step",
            "margin_required_per_lot_account_currency",
        ):
            _positive(getattr(self, name), name)
        if self.maximum_quantity < self.minimum_quantity:
            raise ValueError("maximum_quantity must be >= minimum_quantity")
        if self.quantity_step > self.maximum_quantity:
            raise ValueError("quantity_step cannot exceed maximum_quantity")


def _positive(value: Any, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return Decimal(str(value))


def _non_negative(value: Any, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be finite and non-negative")
    return Decimal(str(value))


def _aware_timestamp(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be ISO-8601 text")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be valid ISO-8601 text") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must include a timezone")
    return parsed


def calculate_research_position_size(
    *,
    specification: InstrumentRiskSpecification | Mapping[str, Any],
    account_equity: float,
    risk_percent: float,
    entry_price: float,
    stop_price: float,
    available_margin: float,
    round_trip_cost_per_lot_account_currency: float,
    cost_source_id: str,
    cost_observed_at: str,
    adverse_slippage_ticks: float = 0.0,
    gap_buffer_ticks: float = 0.0,
    existing_open_risk_account_currency: float | None = None,
    portfolio_risk_cap_percent: float = 100.0,
) -> dict[str, Any]:
    """Size quantity conservatively; never rounds up or fills missing values."""
    if isinstance(specification, Mapping):
        specification = InstrumentRiskSpecification(**dict(specification))
    if not isinstance(specification, InstrumentRiskSpecification):
        raise ValueError("a complete InstrumentRiskSpecification is required")
    specification.validate()
    equity = _positive(account_equity, "account_equity")
    entry = _positive(entry_price, "entry_price")
    stop = _positive(stop_price, "stop_price")
    margin_available = _non_negative(available_margin, "available_margin")
    round_trip_cost = _non_negative(
        round_trip_cost_per_lot_account_currency,
        "round_trip_cost_per_lot_account_currency",
    )
    if existing_open_risk_account_currency is None:
        raise ValueError(
            "existing_open_risk_account_currency is required; "
            "unknown open-position risk must never be treated as zero"
        )
    existing_risk = _non_negative(
        existing_open_risk_account_currency,
        "existing_open_risk_account_currency",
    )
    slippage = _non_negative(adverse_slippage_ticks, "adverse_slippage_ticks")
    gap = _non_negative(gap_buffer_ticks, "gap_buffer_ticks")
    risk_pct = _non_negative(risk_percent, "risk_percent")
    portfolio_cap = _non_negative(portfolio_risk_cap_percent, "portfolio_risk_cap_percent")
    if risk_pct > 100 or portfolio_cap > 100:
        raise ValueError("risk percentages must be between 0 and 100")
    if not isinstance(cost_source_id, str) or not cost_source_id.strip():
        raise ValueError("cost_source_id is required")
    _aware_timestamp(cost_observed_at, "cost_observed_at")
    if entry == stop:
        raise ValueError("entry_price and stop_price must differ")

    tick_size = Decimal(str(specification.tick_size))
    tick_value = Decimal(str(specification.tick_value_per_lot_account_currency))
    distance_ticks = abs(entry - stop) / tick_size
    buffered_ticks = distance_ticks + slippage + gap
    loss_per_lot = buffered_ticks * tick_value + round_trip_cost
    if loss_per_lot <= 0:
        raise ValueError("calculated loss per lot must be positive")

    risk_budget = equity * risk_pct / Decimal("100")
    portfolio_budget = equity * portfolio_cap / Decimal("100")
    remaining_portfolio_risk = max(Decimal("0"), portfolio_budget - existing_risk)
    allowed_risk = min(risk_budget, remaining_portfolio_risk)
    risk_limited_quantity = allowed_risk / loss_per_lot
    margin_per_lot = Decimal(str(specification.margin_required_per_lot_account_currency))
    margin_limited_quantity = margin_available / margin_per_lot
    raw_quantity = min(
        risk_limited_quantity,
        margin_limited_quantity,
        Decimal(str(specification.maximum_quantity)),
    )
    step = Decimal(str(specification.quantity_step))
    minimum = Decimal(str(specification.minimum_quantity))
    quantity = (raw_quantity / step).to_integral_value(rounding=ROUND_DOWN) * step
    if quantity < minimum:
        quantity = Decimal("0")
        status = "BLOCKED_BELOW_MINIMUM_QUANTITY"
    else:
        status = "RESEARCH_SIZE_AVAILABLE"

    estimated_stop_loss = quantity * loss_per_lot
    estimated_margin = quantity * margin_per_lot
    return {
        "status": status,
        "symbol": specification.symbol.strip().upper(),
        "quantity": float(quantity),
        "quantity_unit": "PROVIDER_DEFINED_LOT_OR_CONTRACT",
        "risk_budget": float(risk_budget),
        "portfolio_risk_budget_remaining": float(remaining_portfolio_risk),
        "estimated_loss_at_buffered_stop": float(estimated_stop_loss),
        "loss_per_quantity_unit": float(loss_per_lot),
        "estimated_margin_required": float(estimated_margin),
        "margin_limited_quantity": float(margin_limited_quantity),
        "risk_limited_quantity": float(risk_limited_quantity),
        "buffered_stop_distance_ticks": float(buffered_ticks),
        "account_currency": specification.account_currency.strip().upper(),
        "specification_provenance": {
            "source_id": specification.source_id,
            "observed_at": specification.observed_at,
            "status": "CALLER_ATTESTED_NOT_INDEPENDENTLY_VERIFIED",
        },
        "cost_provenance": {
            "source_id": cost_source_id.strip(),
            "observed_at": cost_observed_at,
            "status": "CALLER_ATTESTED_NOT_INDEPENDENTLY_VERIFIED",
        },
        "unknown_contract_or_cost_inputs_defaulted_to_zero": False,
        "research_only": True,
        "execution_authorized": False,
        "order_submitted": False,
        "limitations": [
            "Contract metadata and costs are caller-attested, not independently authenticated.",
            "The caller must provide values in account currency and the provider's exact quantity unit.",
            "This calculation does not model portfolio correlation, nonlinear derivatives, liquidation, or execution gaps beyond explicit buffers.",
            "A research size is not an order instruction or a guarantee of maximum loss.",
        ],
    }
