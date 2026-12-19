from __future__ import annotations

from unittest.mock import Mock

from security.postgres_tenant_storage import PostgresTenantStorage


class _ReadOnlyPostgresFactory:
    shared_database = True
    schema_migrations_allowed = False

    def __init__(self, *, production_durable: bool) -> None:
        self.production_durable = production_durable

    def __call__(self):
        raise AssertionError("schema readiness test must not open a database connection")


def test_read_only_schema_verification_marks_this_store_initialized():
    factory = _ReadOnlyPostgresFactory(production_durable=True)
    store = PostgresTenantStorage(factory, schema_connection_factory=factory)
    verify = Mock(return_value={"status": "VERIFIED"})
    store.verify_schema = verify

    assert store.ready_for_production is False
    store.initialize_schema()

    verify.assert_called_once_with(connection_factory=factory)
    assert store.ready_for_production is True


def test_schema_verification_does_not_claim_durability_without_provider_attestation():
    factory = _ReadOnlyPostgresFactory(production_durable=False)
    store = PostgresTenantStorage(factory, schema_connection_factory=factory)
    store.verify_schema = Mock(return_value={"status": "VERIFIED"})

    store.initialize_schema()

    assert store.ready_for_production is False


def test_failed_read_only_schema_verification_keeps_store_unready():
    factory = _ReadOnlyPostgresFactory(production_durable=True)
    store = PostgresTenantStorage(factory, schema_connection_factory=factory)

    def reject_schema(*, connection_factory):
        raise RuntimeError("schema verification failed")

    store.verify_schema = reject_schema
    try:
        store.initialize_schema()
    except RuntimeError as exc:
        assert "schema verification failed" in str(exc)
    else:
        raise AssertionError("schema verification failure must block initialization")

    assert store.ready_for_production is False
