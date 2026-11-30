from __future__ import annotations

from core.models import Signal
from core.strategy_engine import StrategyEngine, StrategyInput


def test_strategy_result_preserves_component_scores_for_auditable_review():
    result = StrategyEngine().evaluate(
        StrategyInput(
            trend=85.0,
            pressure=82.0,
            structure=88.0,
            rejection=65.0,
            volume=75.0,
            confirmation=100.0,
            confirmed=True,
            filters_ok=True,
            filters_required=True,
            symbol="EURUSD",
            timeframe="5m",
        )
    )

    assert result.signal is Signal.COMPRA
    assert result.evidence_components == {
        "trend": 85.0,
        "pressure": 82.0,
        "structure": 88.0,
        "rejection": 65.0,
        "volume": 75.0,
        "confirmation": 100.0,
    }
    assert result.filter_blockers == ()


def test_strategy_result_preserves_blocking_reasons_as_counterevidence():
    result = StrategyEngine().evaluate(
        StrategyInput(
            trend=100.0,
            pressure=20.0,
            structure=100.0,
            rejection=60.0,
            volume=80.0,
            confirmation=100.0,
            confirmed=True,
            filters_ok=True,
            filters_required=True,
            symbol="EURUSD",
            timeframe="5m",
        )
    )

    assert result.signal is Signal.AGUARDAR
    assert result.evidence_components is not None
    assert result.evidence_components["pressure"] == 20.0
    assert any("Pressão insuficiente" in reason for reason in result.filter_blockers)
