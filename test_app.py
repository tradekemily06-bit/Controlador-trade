import io
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app import application
from data.models import Candle


def call_app(path, method="GET", payload=None):
    body = json.dumps(payload).encode() if payload is not None else b""
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = headers

    environ = {
        "PATH_INFO": path,
        "REQUEST_METHOD": method,
        "CONTENT_LENGTH": str(len(body)),
        "REMOTE_ADDR": "127.0.0.1",
        "wsgi.input": io.BytesIO(body),
    }
    result = b"".join(application(environ, start_response))
    return captured["status"], json.loads(result)


def test_health_is_simulation_only():
    status, data = call_app("/api/health")
    assert status.startswith("200")
    assert data["mode"] == "SIMULACAO"
    assert data["execution"] == "bloqueada_por_padrao"


def test_preferences_api_persists_selected_mode_without_real_authority():
    status, data = call_app("/api/preferences", "POST", {"selected_mode": "REAL"})
    assert status.startswith("200")
    assert data["preferences"]["selected_mode"] == "REAL"
    assert data["preferences"]["real_execution_enabled"] is False


def test_analyze_uses_core_engine():
    status, data = call_app(
        "/api/analyze",
        "POST",
        {"score": 85, "confirmed": True, "filters_ok": True, "symbol": "EURUSD", "timeframe": "5m"},
    )
    assert status.startswith("200")
    assert data["signal"] == "AGUARDAR"
    assert data["score"] == 85
    assert data["execution_allowed"] is False


def test_unconfirmed_signal_stays_wait():
    status, data = call_app("/api/analyze", "POST", {"score": 95, "confirmed": False})
    assert status.startswith("200")
    assert data["signal"] == "AGUARDAR"


def test_runtime_cycle_is_blocked_before_service_dispatch(monkeypatch):
    import app

    monkeypatch.setattr(
        app.SERVICE,
        "run_mt5_cycle",
        lambda **_: pytest.fail("read-only mission must block before cycle dispatch"),
    )
    status, data = call_app(
        "/api/runtime/cycle",
        "POST",
        {"symbol": "EURUSD", "timeframe": "5m", "limit": 3, "amount": 0.01, "duration_seconds": 60},
    )
    assert status == "403 Forbidden"
    assert data["status"] == "BLOCKED"
    assert data["execution_allowed"] is False
    assert data["execution_authorized"] is False

def test_runtime_close_is_blocked_before_validation_or_mt5_side_effect(monkeypatch):
    import app

    monkeypatch.setattr(
        app.SERVICE,
        "validate_mt5_cycle_identity",
        lambda **_: pytest.fail("read-only mission must block before cycle validation"),
    )
    monkeypatch.setattr(
        app.SERVICE,
        "close_mt5_position",
        lambda **_: pytest.fail("read-only mission must block before MT5 close"),
    )
    status, data = call_app(
        "/api/runtime/close",
        "POST",
        {"cycle_id": "cycle-1", "external_id": "external-1"},
    )
    assert status == "403 Forbidden"
    assert data["status"] == "BLOCKED"
    assert data["closed"] is not True
    assert data["execution_allowed"] is False

def test_runtime_reconcile_forwards_cycle_lineage(monkeypatch):
    import app

    observed = {}

    def reconcile(**kwargs):
        observed.update(kwargs)
        return SimpleNamespace(
            cycle_id=kwargs["cycle_id"],
            terminal_state="COMPLETED",
            outcome="UNKNOWN",
            financial_result=None,
            reconciliation_state=SimpleNamespace(value="UNVERIFIED"),
        )

    monkeypatch.setattr(app.SERVICE, "reconcile_mt5_cycle", reconcile)

    status, data = call_app(
        "/api/runtime/reconcile",
        "POST",
        {"cycle_id": "senior-cycle-001", "external_id": "external-123"},
    )

    assert status.startswith("200")
    assert observed == {"cycle_id": "senior-cycle-001", "external_id": "external-123"}
    assert data["runtime_reconciliation"]["cycle_id"] == "senior-cycle-001"
    assert data["runtime_reconciliation"]["reconciliation_state"] == "UNVERIFIED"


def test_application_uses_safe_provider_by_default():
    import app
    from execution.paper import PaperExecutor

    assert isinstance(app.EXECUTOR, PaperExecutor)


def test_remote_mutation_is_blocked_without_trusted_identity():
    body = json.dumps({"symbol": "EURUSD", "timeframe": "5m"}).encode()
    captured = {}

    def start_response(status, headers):
        captured["status"] = status

    environ = {
        "PATH_INFO": "/api/preferences",
        "REQUEST_METHOD": "POST",
        "CONTENT_LENGTH": str(len(body)),
        "REMOTE_ADDR": "10.0.0.25",
        "wsgi.input": io.BytesIO(body),
    }
    result = b"".join(application(environ, start_response))
    assert captured["status"].startswith("503")
    assert json.loads(result)["error"] == "trusted remote identity provider is not configured"
