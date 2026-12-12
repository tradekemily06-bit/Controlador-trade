from __future__ import annotations

import io
import json

import app
from app import application


def request(path: str, *, method: str = "GET", payload: dict | None = None):
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    raw_body = json.dumps(payload or {}).encode("utf-8")
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "CONTENT_LENGTH": str(len(raw_body)),
        "wsgi.input": io.BytesIO(raw_body),
        "REMOTE_ADDR": "127.0.0.1",
        "HTTP_HOST": "localhost",
        "wsgi.url_scheme": "http",
    }
    body = b"".join(application(environ, start_response))
    return captured["status"], captured["headers"], json.loads(body)


def test_health_endpoint_exposes_critical_runtime_contract():
    status, headers, payload = request("/api/health")

    assert status == "200 OK"
    assert "application/json" in headers["Content-Type"]
    assert payload["ok"] is True
    assert payload["health"] in {"OK", "WARNING", "CRITICAL"}
    assert isinstance(payload["components"], dict)
    assert isinstance(payload["alerts"], list)
    assert payload["execution_allowed"] is False
    assert payload["real"] == "DESABILITADO"


def test_status_and_risk_remain_fail_closed():
    status, _, payload = request("/api/status")
    assert status == "200 OK"
    assert payload["execution_allowed"] is False
    assert payload["real"] == "DESABILITADO"

    status, _, risk = request("/api/risk")
    assert status == "200 OK"
    assert isinstance(risk["allowed"], bool)
    assert isinstance(risk["reason"], str)
    assert isinstance(risk["configured_limits"], dict)


def _unexpected_dispatch(*_args, **_kwargs):
    raise AssertionError("execution dispatch must not be reached in read-only mode")


def test_legacy_demo_cycle_route_is_blocked_before_runtime_dispatch(monkeypatch):
    monkeypatch.setattr(app.SERVICE, "run_mt5_cycle", _unexpected_dispatch)
    status, _, payload = request(
        "/api/runtime/cycle", method="POST",
        payload={"symbol": "EURUSD", "timeframe": "M5", "confirmed": True, "filters_ok": True},
    )
    assert status == "403 Forbidden"
    assert payload["execution_allowed"] is False
    assert payload["signal"] == "AGUARDAR"


def test_legacy_demo_close_route_is_blocked_before_adapter_dispatch(monkeypatch):
    monkeypatch.setattr(app.SERVICE, "validate_mt5_cycle_identity", _unexpected_dispatch)
    monkeypatch.setattr(app.SERVICE, "close_mt5_position", _unexpected_dispatch)
    monkeypatch.setattr(app.SERVICE, "reconcile_mt5_cycle", _unexpected_dispatch)
    status, _, payload = request(
        "/api/runtime/close", method="POST",
        payload={"cycle_id": "cycle-test", "external_id": "123"},
    )
    assert status == "403 Forbidden"
    assert payload["closed"] is False
    assert payload["execution_allowed"] is False


def test_real_prepare_confirm_and_close_routes_are_blocked_before_controller_calls(monkeypatch):
    monkeypatch.setattr(app.REAL_RUNTIME, "prepare", _unexpected_dispatch)
    monkeypatch.setattr(app.REAL_RUNTIME, "confirm", _unexpected_dispatch)
    monkeypatch.setattr(app.REAL_RUNTIME, "close_and_reconcile", _unexpected_dispatch)
    cases = (
        ("/api/runtime/real/prepare", {"request_id": "r1", "symbol": "EURUSD", "signal": "COMPRA", "amount": 0.01, "duration_seconds": 60}),
        ("/api/runtime/real/confirm", {"confirmation_id": "c1", "request_id": "r1", "symbol": "EURUSD", "signal": "COMPRA", "amount": 0.01, "duration_seconds": 60}),
        ("/api/runtime/real/close", {"request_id": "r1", "external_id": "123"}),
    )
    for path, body in cases:
        status, _, payload = request(path, method="POST", payload=body)
        assert status == "403 Forbidden"
        assert payload["execution_allowed"] is False
        assert payload["real"] == "DESABILITADO"
