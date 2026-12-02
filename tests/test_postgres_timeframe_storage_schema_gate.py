from __future__ import annotations

from unittest.mock import patch

from integration.postgres_tenant_connection_timeframe_storage import (
    PostgresTenantConnectionTimeframeStorage,
)


class Factory:
    shared_database = True
    production_durable = True

    def __call__(self):
        raise AssertionError("schema readiness must not open a runtime data connection")


class StorageSpy:
    def __init__(self, *_args, **_kwargs):
        self.initialized = 0
        self.verified = 0

    def initialize_schema(self):
        self.initialized += 1

    def verify_schema(self, *, connection_factory):
        self.verified += 1
        return {"verified": True}


def test_durability_attestation_does_not_grant_runtime_schema_migration_authority():
    factory = Factory()
    storage_spy = StorageSpy()
    with patch(
        "integration.postgres_tenant_connection_timeframe_storage.PostgresTenantStorage",
        return_value=storage_spy,
    ):
        adapter = PostgresTenantConnectionTimeframeStorage(
            factory, schema_connection_factory=factory
        )
        adapter.initialize_schema()

    assert storage_spy.initialized == 0
    assert storage_spy.verified == 1


def test_only_explicit_schema_owner_factory_can_apply_migrations():
    factory = Factory()
    factory.schema_migrations_allowed = True
    storage_spy = StorageSpy()
    with patch(
        "integration.postgres_tenant_connection_timeframe_storage.PostgresTenantStorage",
        return_value=storage_spy,
    ):
        adapter = PostgresTenantConnectionTimeframeStorage(
            factory, schema_connection_factory=factory
        )
        adapter.initialize_schema()

    assert storage_spy.initialized == 1
    assert storage_spy.verified == 0
