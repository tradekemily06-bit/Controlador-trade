from datetime import datetime, timezone

import pytest

from analysis.recommendation_evidence_gate import assess_recommendation_evidence


NOW = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)


def _evidence():
    return {
        "symbol": "EURUSD",
        "timeframe": "5m",
        "signal": "COMPRA",
        "candle_closed": True,
        "provider_id": "provider-demo",
        "provider_verified": True,
        "market_data_integrity_safe": True,
        "market_received_at": "2026-11-28T19:59:30+00:00",
        "strategy_version": "technical-pipeline-v1",
        "evidence_for": ["Tendência alinhada"],
        "evidence_against": ["Resistência próxima"],
        "risk_invalidation": "Fechamento abaixo do último fundo",
        "cost_status": "NET_VERIFIED",
        "news_status": "NO_RELEVANT_EVENT",
        "calendar_status": "NO_RELEVANT_EVENT",
    }


def test_future_market_timestamp_blocks_recommendation():
    evidence = _evidence()
    evidence["market_received_at"] = "2026-11-28T20:01:00+00:00"
    result = assess_recommendation_evidence(evidence, now=NOW, max_market_age_seconds=120)
    assert not result["publishable_directional_recommendation"]
    assert "MARKET_TIMESTAMP_IN_FUTURE" in result["blockers"]


@pytest.mark.parametrize("field,value", [
    ("candle_closed", False),
    ("provider_verified", False),
    ("market_data_integrity_safe", False),
    ("risk_invalidation", ""),
    ("strategy_version", ""),
    ("provider_id", ""),
])
def test_missing_or_untrusted_foundation_blocks_recommendation(field, value):
    evidence = _evidence()
    evidence[field] = value
    result = assess_recommendation_evidence(evidence, now=NOW, max_market_age_seconds=120)
    assert not result["publishable_directional_recommendation"]
    assert "REQUIRED_EVIDENCE_MISSING" in result["blockers"]
    if field == "market_data_integrity_safe":
        assert "MARKET_DATA_INTEGRITY_UNSAFE" in result["blockers"]


def test_naive_clock_is_rejected():
    with pytest.raises(ValueError, match="timezone-aware"):
        assess_recommendation_evidence(_evidence(), now=datetime(2026, 11, 28, 20, 0), max_market_age_seconds=120)


def test_unknown_cost_and_news_states_do_not_pass():
    evidence = _evidence()
    evidence["cost_status"] = "FREE"
    evidence["news_status"] = "MAYBE"
    result = assess_recommendation_evidence(evidence, now=NOW, max_market_age_seconds=120)
    assert not result["publishable_directional_recommendation"]
    assert "REQUIRED_EVIDENCE_MISSING" in result["blockers"]


@pytest.mark.parametrize("field,value", [
    ("signal", []),
    ("cost_status", []),
    ("news_status", {}),
])
def test_unhashable_enum_fields_fail_closed_without_type_error(field, value):
    evidence = _evidence()
    evidence[field] = value
    result = assess_recommendation_evidence(evidence, now=NOW, max_market_age_seconds=120)
    assert not result["publishable_directional_recommendation"]
    assert "REQUIRED_EVIDENCE_MISSING" in result["blockers"]


def test_review_reports_exact_missing_fields_and_freshness_budget():
    evidence = _evidence()
    evidence["provider_verified"] = False
    evidence["risk_invalidation"] = None
    result = assess_recommendation_evidence(evidence, now=NOW, max_market_age_seconds=300)
    assert result["max_market_age_seconds"] == 300
    assert result["missing_fields"] == ["provider_verified", "risk_invalidation"]
    assert result["provider_verified"] is False
    assert result["candle_closed"] is True
