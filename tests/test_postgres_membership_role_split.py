from __future__ import annotations

import pytest

from security.oidc_wsgi import OIDCConfigurationError, OIDCIdentityMiddleware
from security.postgres_tenant_membership import PostgresTenantMembershipStore


class Cursor:
    def __init__(self):
        self.sql = None
        self.params = None

    def execute(self, sql, params=None):
        self.sql = sql
        self.params = params

    def fetchone(self):
        return (1,)

    def close(self):
        pass


class Connection:
    def __init__(self):
        self.cursor_value = Cursor()
        self.closed = False

    def cursor(self):
        return self.cursor_value

    def close(self):
        self.closed = True


class Factory:
    shared_database = True
    production_durable = False

    def __init__(self):
        self.calls = 0
        self.connection = Connection()

    def __call__(self):
        self.calls += 1
        return self.connection


def test_membership_resolution_uses_separate_identity_connection():
    admin = Factory()
    identity = Factory()
    store = PostgresTenantMembershipStore(
        admin, identity_connection_factory=identity
    )
    store._ready = True

    assert store.is_active(
        issuer="https://issuer.example",
        tenant_id="tenant-a",
        subject_id="subject-a",
    ) is True
    assert identity.calls == 1
    assert admin.calls == 0
    assert "controlador_tenant_memberships" in identity.connection.cursor_value.sql
    assert identity.connection.cursor_value.params == (
        "https://issuer.example", "tenant-a", "subject-a"
    )


def test_oidc_middleware_rejects_shared_membership_admin_connection():
    shared = Factory()
    store = PostgresTenantMembershipStore(shared)
    with pytest.raises(OIDCConfigurationError, match="separate read-only identity"):
        OIDCIdentityMiddleware(
            lambda environ, start_response: [],
            issuer="https://issuer.example",
            audience="controlador-api",
            jwks_url="https://issuer.example/.well-known/jwks.json",
            jwks_client=object(),
            membership_resolver=store,
        )
