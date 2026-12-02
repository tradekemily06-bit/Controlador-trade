from __future__ import annotations

import pytest

from integration.postgres_tenant_connection_timeframe_storage import (
    PostgresTenantConnectionTimeframeStorage,
)
from security.postgres_tenant_storage import PostgresTenantStorage


class ConnectionFactory:
    shared_database = True
    production_durable = False

    def __call__(self):
        raise AssertionError("connection should not be opened by constructor tests")


class DurableConnectionFactory(ConnectionFactory):
    production_durable = True
    schema_migrations_allowed = True


def test_postgres_tenant_storage_can_be_configured_without_claiming_durability():
    factory = ConnectionFactory()
    storage = PostgresTenantStorage(factory)

    assert storage.shared_database is True
    assert storage.production_durable is False
    assert storage.ready_for_production is False


def test_timeframe_storage_can_be_configured_without_claiming_durability():
    factory = ConnectionFactory()
    storage = PostgresTenantConnectionTimeframeStorage(factory)

    assert storage.shared_database is True
    assert storage.production_durable is False
    assert storage.ready_for_production is False


def test_schema_migrations_use_separate_unwrapped_factory():
    request_scoped_factory = ConnectionFactory()
    raw_schema_factory = DurableConnectionFactory()

    storage = PostgresTenantStorage(
        request_scoped_factory,
        schema_connection_factory=raw_schema_factory,
    )

    assert storage._connection_factory is request_scoped_factory
    assert storage._schema_connection_factory is raw_schema_factory


def test_timeframe_adapter_keeps_schema_factory_separate_from_request_factory():
    request_scoped_factory = ConnectionFactory()
    raw_schema_factory = DurableConnectionFactory()

    storage = PostgresTenantConnectionTimeframeStorage(
        request_scoped_factory,
        schema_connection_factory=raw_schema_factory,
    )

    assert storage._factory is request_scoped_factory
    assert storage._schema_factory is raw_schema_factory


def test_missing_shared_database_attestation_still_fails_closed():
    class UnattestedFactory:
        production_durable = True

        def __call__(self):
            raise AssertionError("must not connect")

    with pytest.raises(RuntimeError, match="shared PostgreSQL"):
        PostgresTenantStorage(UnattestedFactory())
    with pytest.raises(RuntimeError, match="shared PostgreSQL"):
        PostgresTenantConnectionTimeframeStorage(UnattestedFactory())


def test_postgres_tenant_storage_runs_migrations_through_schema_factory(monkeypatch):
    from security import postgres_schema_migrations

    request_factory = ConnectionFactory()
    schema_factory = DurableConnectionFactory()
    captured = {}
    monkeypatch.setattr(
        postgres_schema_migrations,
        "apply_postgres_migrations",
        lambda factory, migrations: captured.update(factory=factory, migration_count=len(migrations)),
    )
    storage = PostgresTenantStorage(
        request_factory,
        schema_connection_factory=schema_factory,
    )

    storage.initialize_schema()

    assert captured["factory"] is schema_factory
    assert captured["migration_count"] > 0
    assert storage.ready_for_production is False


def test_timeframe_storage_runs_migrations_through_schema_factory(monkeypatch):
    from security import postgres_schema_migrations

    request_factory = ConnectionFactory()
    schema_factory = DurableConnectionFactory()
    captured = {}
    monkeypatch.setattr(
        postgres_schema_migrations,
        "apply_postgres_migrations",
        lambda factory, migrations: captured.update(factory=factory, migration_count=len(migrations)),
    )
    storage = PostgresTenantConnectionTimeframeStorage(
        request_factory,
        schema_connection_factory=schema_factory,
    )

    storage.initialize_schema()

    assert captured["factory"] is schema_factory
    assert captured["migration_count"] > 0
    assert storage.ready_for_production is False
