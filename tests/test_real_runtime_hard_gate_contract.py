from datetime import timedelta
from types import SimpleNamespace

import pytest

import core.real_runtime_controller as real_controller


def test_real_mission_hard_gate_is_compiled_off():
    assert real_controller.REAL_MISSION_ENABLED is False


def test_environment_variables_cannot_enable_real_authorization(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_REAL_EXPLICITLY_ENABLED", "1")
    monkeypatch.setenv("CONTROLADOR_REAL_EXECUTION_ALLOWED", "1")
    monkeypatch.setenv("CONTROLADOR_REAL_AUTHORIZATION_ID", "authorized")
    monkeypatch.setenv("CONTROLADOR_REAL_AUDIT_ID", "audited")

    controller = object.__new__(real_controller.RealRuntimeController)
    controller.broker_id = "ic_markets_mt5_real"

    authorization = controller._authorization()

    assert authorization.explicitly_enabled is False
    assert authorization.real_execution_allowed is False
    assert authorization.active is False


@pytest.mark.parametrize(
    ("method_name", "kwargs"),
    [
        (
            "prepare",
            {
                "request_id": "request-1",
                "symbol": "EURUSD",
                "signal": "COMPRAR",
                "amount": 0.01,
                "duration_seconds": 60,
            },
        ),
        (
            "confirm",
            {
                "confirmation_id": "confirmation-1",
                "request_id": "request-1",
                "symbol": "EURUSD",
                "signal": "COMPRAR",
                "amount": 0.01,
                "duration_seconds": 60,
            },
        ),
        ("close_and_reconcile", {"request_id": "request-1", "external_id": "external-1"}),
        ("reconcile", {"request_id": "request-1", "executed": True}),
    ],
)
def test_real_mutation_methods_block_before_accessing_runtime_or_gateway(method_name, kwargs):
    controller = object.__new__(real_controller.RealRuntimeController)

    with pytest.raises(PermissionError, match="permanentemente desabilitada"):
        getattr(controller, method_name)(**kwargs)


def test_real_status_remains_disabled_even_when_environment_requests_enablement(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_REAL_EXPLICITLY_ENABLED", "1")
    monkeypatch.setenv("CONTROLADOR_REAL_EXECUTION_ALLOWED", "1")
    monkeypatch.setenv("CONTROLADOR_REAL_AUDIT_VERIFIED", "1")
    monkeypatch.setenv("CONTROLADOR_REAL_RISK_APPROVED", "1")
    monkeypatch.setenv("CONTROLADOR_REAL_AUTHORIZATION_ID", "authorized")
    monkeypatch.setenv("CONTROLADOR_REAL_AUDIT_ID", "audited")

    controller = object.__new__(real_controller.RealRuntimeController)
    controller.broker_id = "ic_markets_mt5_real"

    status = controller.status()

    assert status["mission_enabled"] is False
    assert status["explicitly_enabled"] is False
    assert status["real_execution_allowed"] is False
    assert status["authorization_active"] is False
    assert status["audit_verified"] is False
    assert status["risk_approved"] is False
    assert status["broker_available"] is False
    assert status["safety_ready"] is False
    assert status["admitted"] is False
    assert status["execution_allowed"] is False
    assert status["execution_authorized"] is False
    assert status["real"] == "DESABILITADO"
    assert status["real_dispatch"] == "DISABLED_PERMANENTLY"
