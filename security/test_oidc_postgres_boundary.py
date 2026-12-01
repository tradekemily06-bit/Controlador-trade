from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

jwt = pytest.importorskip("jwt")
from cryptography.hazmat.primitives.asymmetric import rsa

from security.oidc_postgres_boundary import OIDCPostgresTenantBoundary
from security.postgres_tenant_context import (
    PostgresTenantAssertionConnectionFactory,
    current_postgres_tenant_assertion,
)


class FakeJWKClient:
    def __init__(self, key):
        self.key = key

    def get_signing_key_from_jwt(self, token):
        return SimpleNamespace(key=self.key)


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
        cursor = FakeCursor(self)
        self._last_cursor = cursor
        return cursor

    def close(self):
        pass


class OIDCPostgresBoundaryTests:
    @classmethod
    def setup_class(cls):
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public_key = cls.private_key.public_key()

    def setup_method(self):
        self.membership = FakeMembership()
        self.raw_connections = []

        def raw_factory():
            connection = FakeConnection()
            self.raw_connections.append(connection)
            return connection

        self.connection_factory = PostgresTenantAssertionConnectionFactory(raw_factory)

    def token(self, **overrides):
        now = datetime.now(timezone.utc)
        claims = {
            "iss": "https://issuer.example",
            "aud": "controlador-api",
            "sub": "user-1",
            "tenant_id": "tenant-1",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=2)).timestamp()),
        }
        claims.update(overrides)
        return jwt.encode(claims, self.private_key, algorithm="RS256", headers={"kid": "test"})

    def boundary(self, app):
        return OIDCPostgresTenantBoundary(
            app,
            issuer="https://issuer.example",
            audience="controlador-api",
            jwks_url="https://issuer.example/jwks.json",
            membership_resolver=self.membership,
            assertion_signer=FakeSigner(),
            jwks_client=FakeJWKClient(self.public_key),
        )

    def test_verified_identity_scopes_eager_and_lazy_database_access(self):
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
                "HTTP_AUTHORIZATION": "Bearer " + self.token(),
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

    def test_inactive_membership_is_rejected_before_application(self):
        self.membership.active = False
        called = []
        boundary = self.boundary(lambda environ, start_response: called.append(True) or [b"no"])
        responses = []
        body = b"".join(boundary(
            {"REQUEST_METHOD": "GET", "HTTP_AUTHORIZATION": "Bearer " + self.token()},
            lambda status, headers: responses.append(status),
        ))
        assert responses == ["401 Unauthorized"]
        assert json.loads(body)["execution_authorized"] is False
        assert called == []

    def test_untrusted_identity_headers_are_never_used(self):
        self.membership.active = False
        boundary = self.boundary(lambda environ, start_response: [b"no"])
        responses = []
        body = b"".join(boundary(
            {
                "REQUEST_METHOD": "GET",
                "HTTP_AUTHORIZATION": "Bearer invalid",
                "HTTP_X_TENANT_ID": "tenant-attacker",
                "REMOTE_USER": "attacker",
            },
            lambda status, headers: responses.append(status),
        ))
        assert responses == ["401 Unauthorized"]
        assert json.loads(body)["execution_authorized"] is False
