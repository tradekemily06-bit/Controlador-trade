from __future__ import annotations

import pytest

from security.postgres_tenant_assertion_connection import (
    PostgresTenantAssertionConnectionFactory,
)
from security.postgres_tenant_context import (
    current_postgres_tenant_assertion,
    postgres_tenant_assertion_scope,
)


class FakeCursor:
    def __init__(self, log):
        self.log = log

    def execute(self, query, params=None):
        self.log.append((query, params))
        return self

    def executemany(self, query, params):
        self.log.append((query, params))
        return self


class FakeConnection:
    def __init__(self, *, autocommit=False):
        self.autocommit = autocommit
        self.log = []
        self.closed = False
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self.log)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class Factory:
    shared_database = True
    production_durable = False

    def __init__(self, *, autocommit=False):
        self.connection = FakeConnection(autocommit=autocommit)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.connection


def test_scoped_factory_fails_closed_without_request_or_worker_assertion():
    base = Factory()
    factory = PostgresTenantAssertionConnectionFactory(base)
    with pytest.raises(RuntimeError, match="outside an authenticated"):
        factory()
    assert base.calls == 0


def test_scoped_cursor_reinjects_assertion_before_every_statement_and_after_commit():
    base = Factory()
    factory = PostgresTenantAssertionConnectionFactory(base)
    assertion = "signed.payload"
    with postgres_tenant_assertion_scope(assertion):
        connection = factory()
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        connection.commit()
        cursor.execute("SELECT 2")
    assert base.connection.log == [
        ("SELECT set_config('app.tenant_assertion', %s, true)", (assertion,)),
        ("SELECT 1", None),
        ("SELECT set_config('app.tenant_assertion', %s, true)", (assertion,)),
        ("SELECT 2", None),
    ]
    assert current_postgres_tenant_assertion() is None


def test_scoped_factory_rejects_autocommit_and_closes_connection():
    base = Factory(autocommit=True)
    factory = PostgresTenantAssertionConnectionFactory(base)
    with postgres_tenant_assertion_scope("signed.payload"):
        with pytest.raises(RuntimeError, match="autocommit=False"):
            factory()
    assert base.connection.closed is True


def test_request_context_is_reset_after_exception():
    with pytest.raises(ValueError):
        with postgres_tenant_assertion_scope("signed.payload"):
            assert current_postgres_tenant_assertion() == "signed.payload"
            raise ValueError("request failed")
    assert current_postgres_tenant_assertion() is None


def test_oidc_middleware_keeps_signed_assertion_bound_until_wsgi_body_is_consumed(monkeypatch):
    import sys
    from types import SimpleNamespace

    from security.oidc_wsgi import OIDCIdentityMiddleware
    from security.postgres_tenant_assertion import PostgresTenantAssertionSigner

    class Jwks:
        def get_signing_key_from_jwt(self, token):
            return SimpleNamespace(key="test-public-key")

    class Membership:
        separate_identity_role_configured = True

        def is_active(self, *, issuer, tenant_id, subject_id):
            return issuer == "https://issuer.example" and tenant_id == "tenant-a" and subject_id == "alice"

    fake_jwt = SimpleNamespace(
        decode=lambda *args, **kwargs: {
            "exp": 2_000_000_000,
            "iat": 1_900_000_000,
            "iss": "https://issuer.example",
            "aud": "controlador-api",
            "sub": "alice",
            "tenant_id": "tenant-a",
        }
    )
    monkeypatch.setitem(sys.modules, "jwt", fake_jwt)
    signer = PostgresTenantAssertionSigner(
        key_id="test-key",
        secret=b"0123456789abcdef0123456789abcdef",
        audience="controlador-postgres-rls",
        issuer="https://issuer.example",
    )

    def app(environ, start_response):
        assert current_postgres_tenant_assertion() is not None

        def body():
            assert current_postgres_tenant_assertion() is not None
            yield b"ok"

        return body()

    middleware = OIDCIdentityMiddleware(
        app,
        issuer="https://issuer.example",
        audience="controlador-api",
        jwks_url="https://issuer.example/.well-known/jwks.json",
        jwks_client=Jwks(),
        membership_resolver=Membership(),
        postgres_assertion_signer=signer,
    )
    response = middleware(
        {"REQUEST_METHOD": "GET", "HTTP_AUTHORIZATION": "Bearer test-token"},
        lambda status, headers: None,
    )
    assert current_postgres_tenant_assertion() is not None
    assert list(response) == [b"ok"]
    assert current_postgres_tenant_assertion() is None
