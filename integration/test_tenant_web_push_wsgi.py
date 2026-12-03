from __future__ import annotations

import io
import json
from http import HTTPStatus

from integration.tenant_web_push_wsgi import TenantPushSubscriptionWSGI, mount_tenant_push_routes
from security.tenant_context import TenantContext


class FakeRegistry:
    def list_devices(self, owner):
        return []

    def register(self, owner, device_id, subscription):
        return {"device_id": device_id, "status": "ACTIVE"}

    def revoke(self, owner, device_id):
        return {"device_id": device_id, "status": "REVOKED"}


class FakeReceiptService:
    def __init__(self):
        self.tokens = []

    def acknowledge(self, token):
        self.tokens.append(token)
        return {"status": "SERVICE_WORKER_ACKNOWLEDGED", "acknowledged": True}


def call_wsgi(app, *, path="/api/push/receipts/ack", method="POST", payload=None, origin="https://app.example.com"):
    raw = json.dumps(payload or {}).encode("utf-8")
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    environ = {
        "PATH_INFO": path,
        "REQUEST_METHOD": method,
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(raw)),
        "HTTP_ORIGIN": origin,
        "wsgi.url_scheme": "https",
        "wsgi.input": io.BytesIO(raw),
    }
    response = b"".join(app(environ, start_response) or [])
    try:
        decoded = json.loads(response)
    except (UnicodeDecodeError, json.JSONDecodeError):
        decoded = response.decode("utf-8")
    return captured, decoded


def build_app(receipts):
    return TenantPushSubscriptionWSGI(
        FakeRegistry(),
        context_resolver=lambda environ: TenantContext("tenant-a", "subject-a"),
        mutation_authorizer=lambda environ: True,
        public_key_provider=lambda: "A" * 87,
        receipt_service=receipts,
        allowed_origin="https://app.example.com",
    )


def test_receipt_ack_endpoint_accepts_only_exact_allowed_origin():
    service = FakeReceiptService()
    app = build_app(service)

    response, payload = call_wsgi(app, payload={"token": "opaque-receipt-token"})

    assert response["status"] == "200 OK"
    assert response["headers"]["Cache-Control"] == "no-store"
    assert payload["acknowledged"] is True
    assert service.tokens == ["opaque-receipt-token"]


def test_receipt_ack_endpoint_rejects_wrong_origin_without_consuming_token():
    service = FakeReceiptService()
    app = build_app(service)

    response, payload = call_wsgi(
        app,
        payload={"token": "opaque-receipt-token"},
        origin="https://attacker.example",
    )

    assert response["status"] == "403 Forbidden"
    assert payload["error"] == "receipt origin is not allowed"
    assert service.tokens == []


def test_receipt_ack_endpoint_fails_closed_when_receipt_service_missing():
    app = build_app(None)

    response, payload = call_wsgi(app, payload={"token": "opaque-receipt-token"})

    assert response["status"] == "503 Service Unavailable"
    assert payload["error"] == "push receipt service is not configured"


def test_receipt_ack_endpoint_rejects_missing_token():
    service = FakeReceiptService()
    app = build_app(service)

    response, payload = call_wsgi(app, payload={})

    assert response["status"] == "400 Bad Request"
    assert payload["error"] == "receipt token is required"


def test_receipt_ack_endpoint_maps_invalid_capability_to_forbidden():
    class InvalidReceiptService:
        def acknowledge(self, token):
            raise PermissionError("invalid token")

    response, payload = call_wsgi(build_app(InvalidReceiptService()), payload={"token": "bad"})

    assert response["status"] == "403 Forbidden"
    assert payload["error"] == "receipt token is invalid or expired"


def test_receipt_ack_endpoint_rejects_wrong_method():
    response, payload = call_wsgi(build_app(FakeReceiptService()), method="GET")

    assert response["status"] == "405 Method Not Allowed"
    assert payload["error"] == "method not allowed"



def test_receipt_ack_endpoint_requires_json_content_type():
    service = FakeReceiptService()
    app = build_app(service)
    raw = b'{"token":"opaque-receipt-token"}'
    captured = {}

    def start_response(status, headers):
        captured["status"] = status

    environ = {
        "PATH_INFO": "/api/push/receipts/ack",
        "REQUEST_METHOD": "POST",
        "CONTENT_TYPE": "text/plain",
        "CONTENT_LENGTH": str(len(raw)),
        "HTTP_ORIGIN": "https://app.example.com",
        "wsgi.url_scheme": "https",
        "wsgi.input": io.BytesIO(raw),
    }
    payload = json.loads(b"".join(app(environ, start_response)))
    assert captured["status"] == "400 Bad Request"
    assert payload["error"] == "content type must be application/json"
    assert service.tokens == []


def test_mount_helper_routes_push_paths_and_preserves_existing_application():
    receipt_service = FakeReceiptService()
    push_routes = build_app(receipt_service)
    fallback_calls = []

    def fallback(environ, start_response):
        fallback_calls.append(environ["PATH_INFO"])
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"fallback"]

    mounted = mount_tenant_push_routes(fallback, push_routes)
    response, payload = call_wsgi(mounted, payload={"token": "opaque-receipt-token"})
    assert response["status"] == "200 OK"
    assert payload["acknowledged"] is True
    assert fallback_calls == []

    response, raw = call_wsgi(mounted, path="/existing", method="GET", payload={})
    assert response["status"] == "200 OK"
    assert raw == "fallback"
    assert fallback_calls == ["/existing"]


def test_receipt_ack_endpoint_rejects_insecure_transport_even_with_https_origin():
    service = FakeReceiptService()
    app = build_app(service)
    raw = json.dumps({"token": "opaque-receipt-token"}).encode("utf-8")
    captured = {}

    def start_response(status, headers):
        captured["status"] = status

    environ = {
        "PATH_INFO": "/api/push/receipts/ack",
        "REQUEST_METHOD": "POST",
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(raw)),
        "HTTP_ORIGIN": "https://app.example.com",
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(raw),
    }
    payload = json.loads(b"".join(app(environ, start_response)))
    assert captured["status"] == "403 Forbidden"
    assert payload["error"] == "receipt ACK requires HTTPS"
    assert service.tokens == []

def test_receipt_ack_accepts_forwarded_https_only_from_configured_proxy(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_TRUST_PROXY_TLS", "1")
    monkeypatch.setenv("CONTROLADOR_TRUSTED_PROXY_CIDRS", "10.20.0.0/16")
    service = FakeReceiptService()
    app = build_app(service)
    raw = json.dumps({"token": "opaque-receipt-token"}).encode("utf-8")
    captured = {}

    def start_response(status, headers):
        captured["status"] = status

    environ = {
        "PATH_INFO": "/api/push/receipts/ack",
        "REQUEST_METHOD": "POST",
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(raw)),
        "HTTP_ORIGIN": "https://app.example.com",
        "HTTP_X_FORWARDED_PROTO": "https",
        "REMOTE_ADDR": "10.20.4.12",
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(raw),
    }
    payload = json.loads(b"".join(app(environ, start_response)))
    assert captured["status"] == "200 OK"
    assert payload["acknowledged"] is True
    assert service.tokens == ["opaque-receipt-token"]


def test_receipt_ack_rejects_forged_forwarded_https_from_untrusted_peer(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_TRUST_PROXY_TLS", "1")
    monkeypatch.setenv("CONTROLADOR_TRUSTED_PROXY_CIDRS", "10.20.0.0/16")
    service = FakeReceiptService()
    app = build_app(service)
    raw = json.dumps({"token": "opaque-receipt-token"}).encode("utf-8")
    captured = {}

    def start_response(status, headers):
        captured["status"] = status

    environ = {
        "PATH_INFO": "/api/push/receipts/ack",
        "REQUEST_METHOD": "POST",
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(raw)),
        "HTTP_ORIGIN": "https://app.example.com",
        "HTTP_X_FORWARDED_PROTO": "https",
        "REMOTE_ADDR": "198.51.100.8",
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(raw),
    }
    payload = json.loads(b"".join(app(environ, start_response)))
    assert captured["status"] == "403 Forbidden"
    assert payload["error"] == "receipt ACK requires HTTPS"
    assert service.tokens == []

