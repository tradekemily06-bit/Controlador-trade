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
