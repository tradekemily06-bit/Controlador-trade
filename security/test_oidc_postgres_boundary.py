from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from security.oidc_postgres_boundary import OIDCPostgresTenantBoundary
from security.postgres_tenant_context import (
    PostgresTenantAssertionConnectionFactory,
    current_postgres_tenant_assertion,
)


class FakeJWTModule:
    def __init__(self, claims):
        self.claims = claims
        self.calls = []

    def decode(self, token, key, **kwargs):
        self.calls.append((token, key, kwargs))
        if token != "valid-oidc-token":
            raise ValueError("invalid token signature")
        return self.claims


class FakeJWKClient:
    def get_signing_key_from_jwt(self, token):
        return SimpleNamespace(key="verified-public-key")


class FakeMembership:
    def __init__(self, active=True):
        self.active = active
        self.calls = []

    def is_active(self, **kwargs):
        self.calls.append(kwargs)
        return self.active


class FakeSigner:
    issuer = "https://issuer.example"
    audience = "controlador-postgres-rls"

    def issue(self, *, tenant_id, subject_id):
        return f"signed-{tenant_id}-{subject_id}.deadbeef"


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=None):
        self.connection.statements.append((query, params))
        return self


class FakeConnection:
    def __init__(self):
        self.statements = []

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass


class TestOIDCPostgresBoundary:
    def setup_method(self):
        self.membership = FakeMembership()
        self.raw_connections = []
        self.claims = {
            "iss": "https://issuer.example",
            "aud": "controlador-api",
            "sub": "user-1",
            "tenant_id": "tenant-1",
            "iat": int(datetime.now(timezone.utc).timestamp()),
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=2)).timestamp()),
        }

        def raw_factory():
            connection = FakeConnection()
            self.raw_connections.append(connection)
            return connection

        self.connection_factory = PostgresTenantAssertionConnectionFactory(raw_factory)

    def install_fake_jwt(self, monkeypatch):
        fake = FakeJWTModule(self.claims)
        monkeypatch.setitem(sys.modules, "jwt", fake)
        return fake

    def boundary(self, app):
        return OIDCPostgresTenantBoundary(
            app,
            issuer="https://issuer.example",
            audience="controlador-api",
            jwks_url="https://issuer.example/jwks.json",
            membership_resolver=self.membership,
            assertion_signer=FakeSigner(),
            jwks_client=FakeJWKClient(),
        )

    def test_verified_identity_scopes_eager_and_lazy_database_access(self, monkeypatch):
        jwt_module = self.install_fake_jwt(monkeypatch)
        observations = []

        def app(environ, start_response):
            observations.append((
                environ["REMOTE_USER"],
                environ["controlador.tenant_id"],
                current_postgres_tenant_assertion(),
            ))
            connection = self.connection_factory()
            connection.execute("SELECT 1")
            start_response("200 OK", [])
            def body():
                observations.append(("lazy", current_postgres_tenant_assertion()))
                connection2 = self.connection_factory()
                connection2.execute("SELECT 2")
                yield b"ok"
            return body()

        boundary = self.boundary(app)
        responses = []
        iterable = boundary(
            {
                "REQUEST_METHOD": "GET",
                "HTTP_AUTHORIZATION": "Bearer valid-oidc-token",
                "HTTP_X_TENANT_ID": "attacker-tenant",
            },
            lambda status, headers: responses.append(status),
        )
        assert responses == ["200 OK"]
        assert observations[0] == (
            "user-1", "tenant-1", "signed-tenant-1-user-1.deadbeef"
        )
        assert current_postgres_tenant_assertion() is None
        assert b"".join(iterable) == b"ok"
        assert observations[1] == ("lazy", "signed-tenant-1-user-1.deadbeef")
        assert self.raw_connections[0].statements[0][0].startswith("SELECT set_config")
        assert self.raw_connections[1].statements[0][0].startswith("SELECT set_config")
        assert current_postgres_tenant_assertion() is None
        assert self.membership.calls == [{
            "issuer": "https://issuer.example",
            "tenant_id": "tenant-1",
            "subject_id": "user-1",
        }]
        assert jwt_module.calls[0][2]["algorithms"] == ["RS256", "ES256"]
        assert jwt_module.calls[0][2]["issuer"] == "https://issuer.example"
        assert jwt_module.calls[0][2]["audience"] == "controlador-api"

    def test_inactive_membership_is_rejected_before_application(self, monkeypatch):
        self.install_fake_jwt(monkeypatch)
        self.membership.active = False
        called = []
        boundary = self.boundary(lambda environ, start_response: called.append(True) or [b"no"])
        responses = []
        body = b"".join(boundary(
            {"REQUEST_METHOD": "GET", "HTTP_AUTHORIZATION": "Bearer valid-oidc-token"},
            lambda status, headers: responses.append(status),
        ))
        assert responses == ["401 Unauthorized"]
        assert json.loads(body)["execution_authorized"] is False
        assert called == []

    def test_untrusted_identity_headers_are_never_used(self, monkeypatch):
        self.install_fake_jwt(monkeypatch)
        boundary = self.boundary(lambda environ, start_response: [b"no"])
        responses = []
        body = b"".join(boundary(
            {
                "REQUEST_METHOD": "GET",
                "HTTP_AUTHORIZATION": "Bearer invalid-token",
                "HTTP_X_TENANT_ID": "tenant-attacker",
                "REMOTE_USER": "attacker",
            },
            lambda status, headers: responses.append(status),
        ))
        assert responses == ["401 Unauthorized"]
        assert json.loads(body)["execution_authorized"] is False

    def test_push_receipt_ack_uses_scoped_capability_without_foreground_bearer(self):
        calls = []
        boundary = self.boundary(
            lambda environ, start_response: calls.append(environ) or [b"ack"]
        )
        environ = {
            "REQUEST_METHOD": "POST",
            "PATH_INFO": "/api/push/receipts/ack",
            "HTTP_ORIGIN": "https://app.example",
            "CONTENT_TYPE": "application/json",
        }
        body = b"".join(boundary(environ, lambda status, headers: None))
        assert body == b"ack"
        assert calls == [environ]
        assert self.membership.calls == []

    def test_push_receipt_ack_exception_does_not_bypass_oidc_for_other_routes(self, monkeypatch):
        self.install_fake_jwt(monkeypatch)
        called = []
        boundary = self.boundary(
            lambda environ, start_response: called.append(True) or [b"unexpected"]
        )
        responses = []
        body = b"".join(boundary(
            {
                "REQUEST_METHOD": "POST",
                "PATH_INFO": "/api/push/subscriptions",
                "HTTP_ORIGIN": "https://app.example",
                "CONTENT_TYPE": "application/json",
            },
            lambda status, headers: responses.append(status),
        ))
        assert responses == ["401 Unauthorized"]
        assert json.loads(body)["execution_authorized"] is False
        assert called == []

    def test_health_liveness_bypasses_oidc_only_for_exact_get_route(self):
        calls = []
        boundary = self.boundary(
            lambda environ, start_response: calls.append(
                (environ.get("REQUEST_METHOD"), environ.get("PATH_INFO"))
            ) or [b"live"]
        )
        responses = []
        body = b"".join(boundary(
            {"REQUEST_METHOD": "GET", "PATH_INFO": "/api/health/live"},
            lambda status, headers: responses.append(status),
        ))
        assert body == b"live"
        assert calls == [("GET", "/api/health/live")]
        assert self.membership.calls == []

        for method, path in (
            ("GET", "/api/health"),
            ("POST", "/api/health/live"),
            ("GET", "/api/health/live/extra"),
        ):
            responses = []
            body = b"".join(boundary(
                {"REQUEST_METHOD": method, "PATH_INFO": path},
                lambda status, headers: responses.append(status),
            ))
            assert responses == ["401 Unauthorized"]
            assert json.loads(body)["execution_authorized"] is False
        assert calls == [("GET", "/api/health/live")]

    def test_self_authenticated_integration_routes_bypass_oidc_only_on_exact_shapes(self):
        calls = []
        boundary = self.boundary(
            lambda environ, start_response: calls.append(
                (environ.get("REQUEST_METHOD"), environ.get("PATH_INFO"))
            ) or [b"accepted"]
        )
        allowed = (
            ("GET", "/api/health/live"),
            ("GET", "/api/oauth/ctrader/callback"),
            ("POST", "/api/webhooks/tradingview/connection-123"),
            ("POST", "/api/bridge/mt5/candles"),
            ("POST", "/api/bridge/mt5/connections/connection-123/candles"),
        )
        for method, path in allowed:
            responses = []
            body = b"".join(boundary(
                {"REQUEST_METHOD": method, "PATH_INFO": path},
                lambda status, headers: responses.append(status),
            ))
            assert body == b"accepted"
            assert responses == []

        denied = (
            ("GET", "/api/health"),
            ("GET", "/api/oauth/ctrader/callback/extra"),
            ("POST", "/api/oauth/ctrader/callback"),
            ("POST", "/api/webhooks/tradingview/"),
            ("POST", "/api/webhooks/tradingview/connection-123/extra"),
            ("GET", "/api/webhooks/tradingview/connection-123"),
            ("GET", "/api/bridge/mt5/candles"),
            ("POST", "/api/bridge/mt5/connections//candles"),
            ("POST", "/api/bridge/mt5/connections/connection-123/extra/candles"),
        )
        for method, path in denied:
            responses = []
            body = b"".join(boundary(
                {"REQUEST_METHOD": method, "PATH_INFO": path},
                lambda status, headers: responses.append(status),
            ))
            assert responses == ["401 Unauthorized"]
            assert json.loads(body)["execution_authorized"] is False

        assert calls == list(allowed)
        assert self.membership.calls == []
