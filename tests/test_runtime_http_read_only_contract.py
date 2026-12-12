from __future__ import annotations

import io
import json

import app
from app import application


class PayloadMustNotBeRead:
    def read(self, *_args, **_kwargs):
        raise AssertionError("read-only mission must block before reading the request body")


def _request(path: str, *, payload_stream=None, content_length: int = 2):
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "CONTENT_LENGTH": str(content_length),
        "wsgi.input": payload_stream if payload_stream is not None else io.BytesIO(b"{}"),
        "REMOTE_ADDR": "127.0.0.1",
        "HTTP_HOST": "localhost",
        "wsgi.url_scheme": "http",
    }
    body = b"".join(application(environ, start_response))
    return captured["status"], captured["headers"], json.loads(body)


def test_read_only_mission_is_permanent_and_covers_runtime_mutation_routes():
    assert app.READ_ONLY_MISSION is True
    assert app.READ_ONLY_BLOCKED_RUNTIME_POST_PATHS == frozenset({
        "/api/runtime/cycle",
        "/api/runtime/close",
        "/api/runtime/real/prepare",
        "/api/runtime/real/confirm",
        "/api/runtime/real/reconcile",
        "/api/runtime/real/close",
        # DEMO reconciliation also changes runtime state and is blocked.
        "/api/runtime/reconcile",
    })


def test_runtime_mutation_routes_block_before_payload_read_or_service_dispatch(monkeypatch):
    def unexpected_dispatch(*_args, **_kwargs):
        raise AssertionError("runtime dispatch must never be reached in read-only mission")

    monkeypatch.setattr(app.SERVICE, "run_mt5_cycle", unexpected_dispatch)
    monkeypatch.setattr(app.SERVICE, "close_mt5_position", unexpected_dispatch)
    monkeypatch.setattr(app.SERVICE, "reconcile_mt5_cycle", unexpected_dispatch)
    monkeypatch.setattr(app.REAL_RUNTIME, "prepare", unexpected_dispatch)
    monkeypatch.setattr(app.REAL_RUNTIME, "confirm", unexpected_dispatch)
    monkeypatch.setattr(app.REAL_RUNTIME, "reconcile", unexpected_dispatch)
    monkeypatch.setattr(app.REAL_RUNTIME, "close_and_reconcile", unexpected_dispatch)

    paths = sorted(app.READ_ONLY_BLOCKED_RUNTIME_POST_PATHS)
    for path in paths:
        status, headers, payload = _request(path, payload_stream=PayloadMustNotBeRead())
        assert status == "403 Forbidden", path
        assert "application/json" in headers["Content-Type"]
        assert payload["status"] == "BLOCKED"
        assert payload["execution_allowed"] is False
        assert payload["execution_authorized"] is False
        assert payload["real_execution_allowed"] is False
        assert payload["explicitly_enabled"] is False


def test_market_analysis_route_is_not_part_of_runtime_execution_block(monkeypatch):
    monkeypatch.setattr(app.SECURITY, "allow", lambda _environ: True)
    def unavailable_analysis(**_kwargs):
        raise RuntimeError("market data unavailable for contract test")

    monkeypatch.setattr(app.SERVICE, "analyze_mt5_market", unavailable_analysis)
    payload = json.dumps({"symbol": "EURUSD", "timeframe": "5m"}).encode("utf-8")
    status, _, response = _request(
        "/api/runtime/analysis",
        payload_stream=io.BytesIO(payload),
        content_length=len(payload),
    )
    assert status == "503 Service Unavailable"
    assert response["error"] == "dados de mercado indisponíveis"
    assert response["execution_allowed"] is False
