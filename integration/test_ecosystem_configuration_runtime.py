import pytest

from integration.ecosystem_configuration_runtime import ConfiguredEcosystemService


def test_configured_service_exposes_safe_preferences_and_notification_summary():
    service = ConfiguredEcosystemService()
    preferences = service.get_preferences()
    assert preferences["default_symbol"] == "EURUSD"
    assert preferences["candle"]["style"] == "CANDLESTICK"
    assert preferences["autonomous_operation_enabled"] is False
    assert preferences["real_execution_enabled"] is False
    assert service.notification_summary()["count"] == 0


def test_candle_preferences_are_updated_through_service_boundary():
    service = ConfiguredEcosystemService()
    updated = service.update_candle_preferences({"style": "HOLLOW", "color_mode": "CUSTOM", "bullish_color": "#00ff00"})
    assert updated["candle"]["style"] == "HOLLOW"
    assert updated["candle"]["color_mode"] == "CUSTOM"
    assert updated["candle"]["bullish_color"] == "#00ff00"


def test_ecosystem_update_surfaces_as_important_notification():
    service = ConfiguredEcosystemService()
    item = service.publish_ecosystem_update("Atualização disponível", "Uma atualização do ecossistema requer atenção.")
    summary = service.notification_summary()
    assert item["kind"] == "SYSTEM_UPDATE"
    assert item["severity"] == "IMPORTANT"
    assert summary["count"] == 1


def test_preferences_cannot_enable_real_or_autonomy():
    service = ConfiguredEcosystemService()
    try:
        service.update_preferences({"real_execution_enabled": True})
    except ValueError:
        pass
    else:
        raise AssertionError("REAL execution must remain outside preferences")

    try:
        service.update_preferences({"autonomous_operation_enabled": True})
    except ValueError:
        pass
    else:
        raise AssertionError("autonomy must remain outside preferences")


def test_mt5_senior_context_uses_only_observed_risk_domains():
    from core.operational_state import OperationalState
    from data.models import Candle
    from datetime import datetime, timezone

    service = ConfiguredEcosystemService()
    candles = tuple(Candle(datetime(2026, 1, 1, minute=i, tzinfo=timezone.utc), 100 + i, 101 + i, 99 + i, 100 + i, 10 + i) for i in range(3))
    state = OperationalState(balance=1000, equity=1005, open_positions=1, net_position=0.01, exposure=100, trades_today=2, consecutive_losses=0)
    context = service._build_mt5_senior_context(candles, state)
    assert context.quality.value == "COMPLETE"
    assert context.execution_authorized is False
    assert context.risk_assessment.execution_authorized is False
    assert {item.domain.value for item in context.risk_assessment.observations} == {"CAPITAL", "POSITION", "DATA_QUALITY"}


@pytest.mark.parametrize("provider", ["ic_markets_mt5_demo", "paper"])
def test_mt5_cycle_is_blocked_before_runtime_or_provider_dispatch(provider):
    service = ConfiguredEcosystemService(execution_provider=provider)

    with pytest.raises(
        PermissionError,
        match="desabilitados nesta missão somente leitura",
    ):
        service.run_mt5_cycle(symbol="EURUSD", timeframe="5m", limit=3)


def test_mt5_runtime_uses_the_single_controlled_automation_service(tmp_path):
    from core.operational_runtime import build_operational_runtime
    service = ConfiguredEcosystemService(operational_runtime=build_operational_runtime(tmp_path))
    assert service.trading_runtime is not None
    assert service.trading_runtime.automation_service is service.automation


def test_operational_incident_is_exposed_through_notification_channel():
    from core.operational_runtime import build_operational_runtime
    service = ConfiguredEcosystemService(operational_runtime=build_operational_runtime(__import__("pathlib").Path("/tmp/controlador-notification-test")))
    service.operational_observability = lambda: {
        "execution": {"state": "BLOCKED"},
        "recovery": {"state": "SAFE_TO_RESUME"},
        "reconciliation": {"pending_request_ids": [], "unknown_request_ids": []},
        "kill_switch": {"enabled": False},
        "runtime_health": {"state": "OK"},
        "market_data": {"health": "HEALTHY"},
    }

    summary = service.notification_summary()

    assert summary["count"] == 1
    assert summary["critical_count"] == 1
    assert summary["items"][0]["notification_id"] == "operational-EXECUTION_BLOCKED"
    assert summary["items"][0]["kind"] == "EXECUTION"
    assert summary["items"][0]["severity"] == "CRITICAL"
    assert summary["items"][0]["blocking"] is True


def test_healthy_operational_observability_does_not_create_incident_notifications():
    from core.operational_runtime import build_operational_runtime
    service = ConfiguredEcosystemService(operational_runtime=build_operational_runtime(__import__("pathlib").Path("/tmp/controlador-notification-test-healthy")))
    service.operational_observability = lambda: {
        "execution": {"state": "READY_DEMO"},
        "recovery": {"state": "SAFE_TO_RESUME"},
        "reconciliation": {"pending_request_ids": [], "unknown_request_ids": []},
        "kill_switch": {"enabled": False},
        "runtime_health": {"state": "OK"},
        "market_data": {"health": "HEALTHY"},
    }

    assert service.notification_summary()["count"] == 0
