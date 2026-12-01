from __future__ import annotations

import pytest

from security.postgres_tenant_membership import PostgresTenantMembershipStore
from security.postgres_tenant_storage import PostgresTenantStorage


class _Factory:
    shared_database = True
    production_durable = False

    def __init__(self, role: str):
        self.role = role
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.role


def test_identity_lookup_and_membership_administration_use_distinct_factories():
    identity = _Factory("identity-reader-connection")
    admin = _Factory("membership-admin-connection")
    store = PostgresTenantMembershipStore(
        identity,
        administration_connection_factory=admin,
    )
    store._ready = True

    assert store._connect() == "identity-reader-connection"
    assert store._connect_admin() == "membership-admin-connection"
    assert identity.calls == 1
    assert admin.calls == 1


def test_membership_administration_fails_closed_without_separate_admin_factory():
    identity = _Factory("identity-reader-connection")
    store = PostgresTenantMembershipStore(identity)
    store._ready = True

    with pytest.raises(RuntimeError, match="separate privileged connection factory"):
        store._connect_admin()
    assert identity.calls == 0


def test_runtime_membership_initialization_only_verifies_schema(monkeypatch):
    identity = _Factory("identity-reader-connection")
    store = PostgresTenantMembershipStore(identity)
    captured = {}

    def verify(self, *, connection_factory=None, expected_role=""):
        captured["factory"] = connection_factory
        captured["role"] = expected_role
        return {"schema_verified": True}

    def forbidden_migration(self):
        raise AssertionError("runtime identity must never run schema DDL")

    monkeypatch.setattr(PostgresTenantStorage, "verify_schema", verify)
    monkeypatch.setattr(PostgresTenantStorage, "initialize_schema", forbidden_migration)

    store.initialize_schema()

    assert store._ready is True
    assert captured == {
        "factory": identity,
        "role": "controlador_identity_reader",
    }
    assert identity.calls == 0
