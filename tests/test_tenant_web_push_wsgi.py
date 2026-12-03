import base64
import io
import json

from integration.tenant_web_push_wsgi import TenantPushSubscriptionWSGI
from security.push_subscription_registry import TenantPushSubscriptionRegistry
from security.tenant_context import TenantContext


class Store:
    production_durable = True
    encrypted_at_rest = True

    def __init__(self):
        self.rows = {}

    def list_for_owner(self, context):
        return [
            {**value, "device_id": key}
            for (tenant, subject, key), value in self.rows.items()
            if tenant == context.tenant_id and subject == context.subject_id
        ]

    def put_for_owner(self, context, device_id, record):
        self.rows[(context.tenant_id, context.subject_id, device_id)] = record

    def delete_for_owner(self, context, device_id):
        return self.rows.pop((context.tenant_id, context.subject_id, device_id), None) is not None


def request(app, path, method="GET", payload=None, context=None, mutation=True, origin=None):
    body = json.dumps(payload).encode() if payload is not None else b""
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    environ = {
        "PATH_INFO": path,
        "REQUEST_METHOD": method,
        "CONTENT_LENGTH": str(len(body)),
        "CONTENT_TYPE": "application/json" if method.upper() == "POST" else "",
        "wsgi.url_scheme": "https",
        "wsgi.input": io.BytesIO(body),
    }
    if origin is not None:
        environ["HTTP_ORIGIN"] = origin
    app.context_resolver = lambda _: context
    app.mutation_authorizer = lambda _: mutation
    response = app(environ, start_response)
    return captured, b"".join(response or [])


def _valid_subscription():
    public_key = b"\x04" + b"p" * 64
    return {
        "endpoint": "https://fcm.googleapis.com/fcm/send/example",
        "keys": {
            "p256dh": base64.urlsafe_b64encode(public_key).decode().rstrip("="),
            "auth": base64.urlsafe_b64encode(b"a" * 16).decode().rstrip("="),
        },
        "expirationTime": None,
    }


def test_routes_require_trusted_context_and_mutation_authorization():
    app = TenantPushSubscriptionWSGI(
        TenantPushSubscriptionRegistry(Store()),
        context_resolver=lambda _: None,
        mutation_authorizer=lambda _: True,
    )
    captured, _ = request(app, "/api/push/subscriptions")
    assert captured["status"] == "401 Unauthorized"

    captured, _ = request(
        app,
        "/api/push/subscriptions",
        method="POST",
        payload={"device_id": "browser-1", "subscription": _valid_subscription()},
        context=TenantContext("tenant-a", "alice"),
        mutation=False,
    )
    assert captured["status"] == "403 Forbidden"


def test_register_list_and_revoke_are_owner_scoped():
    app = TenantPushSubscriptionWSGI(
        TenantPushSubscriptionRegistry(Store()),
        context_resolver=lambda _: TenantContext("tenant-a", "alice"),
        mutation_authorizer=lambda _: True,
    )
    captured, body = request(
        app,
        "/api/push/subscriptions",
        method="POST",
        payload={"device_id": "browser-1", "subscription": _valid_subscription()},
        context=TenantContext("tenant-a", "alice"),
    )
    assert captured["status"] == "201 Created"
    assert json.loads(body)["device"]["status"] == "ACTIVE"

    captured, body = request(
        app,
        "/api/push/subscriptions",
        context=TenantContext("tenant-a", "bob"),
    )
    assert captured["status"] == "200 OK"
    assert json.loads(body)["devices"] == []

    captured, body = request(
        app,
        "/api/push/subscriptions/browser-1",
        method="DELETE",
        context=TenantContext("tenant-a", "alice"),
    )
    assert captured["status"] == "200 OK"
    assert json.loads(body)["device"]["revoked"] is True


def test_rejects_bad_payload_and_unknown_route_falls_through():
    app = TenantPushSubscriptionWSGI(
        TenantPushSubscriptionRegistry(Store()),
        context_resolver=lambda _: TenantContext("tenant-a", "alice"),
        mutation_authorizer=lambda _: True,
    )
    captured, _ = request(
        app,
        "/api/push/subscriptions",
        method="POST",
        payload={"device_id": "../bad", "subscription": _valid_subscription()},
        context=TenantContext("tenant-a", "alice"),
    )
    assert captured["status"] == "400 Bad Request"
    assert app({"PATH_INFO": "/api/other", "REQUEST_METHOD": "GET"}, lambda *_: None) is None


def test_authenticated_public_key_endpoint_exposes_only_vapid_public_key():
    app = TenantPushSubscriptionWSGI(
        TenantPushSubscriptionRegistry(Store()),
        context_resolver=lambda _: TenantContext("tenant-a", "alice"),
        mutation_authorizer=lambda _: True,
        public_key_provider=lambda: "A" * 87,
    )
    captured, body = request(
        app,
        "/api/push/public-key",
        context=TenantContext("tenant-a", "alice"),
    )
    assert captured["status"] == "200 OK"
    assert json.loads(body) == {"public_key": "A" * 87}


def test_public_key_endpoint_fails_closed_when_not_configured_or_malformed():
    for provider in (None, lambda: "not-a-valid-vapid-key"):
        app = TenantPushSubscriptionWSGI(
            TenantPushSubscriptionRegistry(Store()),
            context_resolver=lambda _: TenantContext("tenant-a", "alice"),
            mutation_authorizer=lambda _: True,
            public_key_provider=provider,
        )
        captured, _ = request(
            app,
            "/api/push/public-key",
            context=TenantContext("tenant-a", "alice"),
        )
        assert captured["status"] == "503 Service Unavailable"



def test_service_worker_receipt_route_uses_scoped_capability_and_exact_origin():
    class ReceiptService:
        def __init__(self):
            self.tokens = []

        def acknowledge(self, token):
            self.tokens.append(token)
            return {"status": "SERVICE_WORKER_ACKNOWLEDGED", "acknowledged": True}

    receipts = ReceiptService()
    app = TenantPushSubscriptionWSGI(
        TenantPushSubscriptionRegistry(Store()),
        context_resolver=lambda _: None,
        mutation_authorizer=lambda _: False,
        receipt_service=receipts,
        allowed_origin="https://app.example.com",
    )

    captured, body = request(
        app, "/api/push/receipts/ack", method="POST",
        payload={"token": "opaque-capability"},
        origin="https://app.example.com",
    )
    assert captured["status"] == "200 OK"
    assert json.loads(body)["status"] == "SERVICE_WORKER_ACKNOWLEDGED"
    assert receipts.tokens == ["opaque-capability"]

    denied, _ = request(
        app, "/api/push/receipts/ack", method="POST",
        payload={"token": "opaque-capability"},
        origin="https://attacker.example",
    )
    assert denied["status"] == "403 Forbidden"


def test_receipt_route_requires_explicit_https_origin_when_enabled():
    try:
        TenantPushSubscriptionWSGI(
            TenantPushSubscriptionRegistry(Store()),
            context_resolver=lambda _: None,
            mutation_authorizer=lambda _: False,
            receipt_service=object(),
            allowed_origin="http://app.example.com",
        )
    except ValueError as exc:
        assert "HTTPS allowed_origin" in str(exc)
    else:
        raise AssertionError("non-HTTPS receipt origin must be rejected")
