import io
import json

from app import application


def request(path, method="GET", payload=None):
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    captured = {}

    def start_response(status, headers):
        captured["status"] = status

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "CONTENT_LENGTH": str(len(body)),
        "CONTENT_TYPE": "application/json" if payload is not None else "",
        "wsgi.input": io.BytesIO(body),
        "REMOTE_ADDR": "203.0.113.25",
    }
    response = b"".join(application(environ, start_response))
    return captured["status"], json.loads(response)


def test_remote_decision_history_reads_fail_closed(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "true")

    for path in ("/api/memory", "/api/statistics"):
        status, payload = request(path)
        assert status == "503 Service Unavailable"
        assert payload["code"] == "TENANT_ISOLATION_NOT_IMPLEMENTED"
        assert payload["execution_allowed"] is False


def test_remote_decision_history_writes_fail_closed_before_service_mutation(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "1")

    cases = (
        ("/api/analyze", {"score": 95, "confirmed": True, "symbol": "EURUSD"}),
        ("/api/replay", {"cases": [{"score": 80, "confirmed": True}]}),
        ("/api/outcome", {"decision_id": "unknown", "outcome": "WIN"}),
    )
    for path, payload in cases:
        status, response = request(path, "POST", payload)
        assert status == "503 Service Unavailable"
        assert response["code"] == "TENANT_ISOLATION_NOT_IMPLEMENTED"
        assert response["execution_allowed"] is False



def test_remote_market_routes_fail_closed_before_legacy_broker_service(monkeypatch):
    import app as app_module

    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "true")
    monkeypatch.setattr(
        app_module.SERVICE,
        "analyze_mt5_market",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("broker analysis must not run")),
    )
    monkeypatch.setattr(
        app_module.SERVICE,
        "get_mt5_assets",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("asset lookup must not run")),
    )

    cases = (
        ("/api/runtime/analysis", "POST", {"symbol": "EURUSD", "timeframe": "5m"}),
        ("/api/market/assets", "GET", None),
    )
    for path, method, payload in cases:
        status, response = request(path, method, payload)
        assert status == "503 Service Unavailable"
        assert response["code"] == "TENANT_ISOLATION_NOT_IMPLEMENTED"
        assert response["execution_allowed"] is False



def test_remote_risk_policy_route_fails_closed_before_global_risk_service(monkeypatch):
    import app as app_module

    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "true")
    monkeypatch.setattr(
        app_module.SERVICE,
        "risk_status",
        lambda: (_ for _ in ()).throw(AssertionError("global risk policy must not be served")),
    )
    status, response = request("/api/risk", "GET")
    assert status == "503 Service Unavailable"
    assert response["code"] == "TENANT_ISOLATION_NOT_IMPLEMENTED"
    assert response["execution_allowed"] is False



def test_remote_global_news_connections_and_saas_routes_fail_closed(monkeypatch):
    import app as app_module

    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "true")
    monkeypatch.setattr(
        app_module.SERVICE,
        "news_status",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("global news provider must not be queried")),
    )
    monkeypatch.setattr(
        app_module.SERVICE,
        "connections",
        lambda: (_ for _ in ()).throw(AssertionError("global connection state must not be served")),
    )
    monkeypatch.setattr(
        app_module.SERVICE,
        "saas_status",
        lambda: (_ for _ in ()).throw(AssertionError("global SaaS state must not be served")),
    )

    for path in ("/api/news", "/api/connections", "/api/saas/status"):
        status, response = request(path, "GET")
        assert status == "503 Service Unavailable"
        assert response["code"] == "TENANT_ISOLATION_NOT_IMPLEMENTED"
        assert response["execution_allowed"] is False



def test_remote_detailed_runtime_status_routes_fail_closed(monkeypatch):
    import app as app_module

    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "true")
    monkeypatch.setattr(
        app_module.SERVICE,
        "system_status",
        lambda: (_ for _ in ()).throw(AssertionError("global runtime telemetry must not be exposed")),
    )
    monkeypatch.setattr(
        app_module.REAL_RUNTIME,
        "status",
        lambda: (_ for _ in ()).throw(AssertionError("global REAL runtime telemetry must not be exposed")),
    )

    for path in ("/api/health", "/api/status", "/api/runtime/real/status"):
        status, response = request(path, "GET")
        assert status == "503 Service Unavailable"
        assert response["code"] == "REMOTE_OPERATOR_STATUS_NOT_CONFIGURED"
        assert response["execution_allowed"] is False


def test_remote_liveness_remains_independent_of_runtime_services(monkeypatch):
    import app as app_module

    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "true")
    monkeypatch.setattr(
        app_module.SERVICE,
        "system_status",
        lambda: (_ for _ in ()).throw(AssertionError("liveness must not query runtime status")),
    )
    monkeypatch.setattr(
        app_module.REAL_RUNTIME,
        "status",
        lambda: (_ for _ in ()).throw(AssertionError("liveness must not query REAL runtime")),
    )
    status, response = request("/api/health/live", "GET")
    assert status == "200 OK"
    assert response["live"] is True
