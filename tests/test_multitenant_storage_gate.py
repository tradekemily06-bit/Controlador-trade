from __future__ import annotations

import pytest

from integration.standalone_runtime import StandaloneRuntime
from integration.multitenant_storage_gate import (
    REQUIRED_MULTI_TENANT_STORES,
    validate_multi_tenant_storage_gate,
)


def test_local_simulation_does_not_require_remote_storage_adapters() -> None:
    validate_multi_tenant_storage_gate(required=False, configured_adapters={})


def test_multi_tenant_gate_rejects_missing_adapters_and_names_them() -> None:
    with pytest.raises(RuntimeError, match="SQLite fallback forbidden") as error:
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters={"assistant_conversation_storage": object()},
        )

    assert "tenant_oauth_token_storage" in str(error.value)
    assert "tenant_notification_outbox" in str(error.value)


class _SharedDurableProvider:
    shared_database = True
    production_durable = True
    backup_restore_verified = True


class _AttestedAdapter:
    def __init__(self):
        self._connection_factory = _SharedDurableProvider()


class _TrustedMembershipAdapter(_AttestedAdapter):
    trusted_membership = True


class _ReadyWorkerAdapter(_AttestedAdapter):
    ready_for_production = True


class _AttestedCalendarAdapter:
    def __init__(self):
        self._read_connection_factory = _SharedDurableProvider()
        self._ingest_connection_factory = _SharedDurableProvider()


def _fully_attested_adapters():
    adapters = {name: _AttestedAdapter() for name in REQUIRED_MULTI_TENANT_STORES}
    adapters["economic_calendar_store"] = _AttestedCalendarAdapter()
    adapters["tenant_connection_timeframe_storage"] = _ReadyWorkerAdapter()
    adapters["tenant_membership_resolver"] = _TrustedMembershipAdapter()
    return adapters


def test_multi_tenant_gate_accepts_only_explicit_shared_durable_adapters() -> None:
    validate_multi_tenant_storage_gate(
        required=True,
        configured_adapters=_fully_attested_adapters(),
    )


def test_multi_tenant_gate_rejects_present_but_unattested_sqlite_adapters() -> None:
    adapters = _fully_attested_adapters()
    adapters["news_evidence_storage"] = object()
    with pytest.raises(RuntimeError, match="shared PostgreSQL"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_non_durable_provider() -> None:
    adapters = _fully_attested_adapters()
    adapters["tenant_signal_evidence_storage"]._connection_factory.production_durable = False
    with pytest.raises(RuntimeError, match="production-durability"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_adapter_self_attestation_without_provider() -> None:
    adapters = _fully_attested_adapters()
    class SpoofedAdapter:
        shared_database = True
        production_durable = True
    adapters["news_evidence_storage"] = SpoofedAdapter()
    with pytest.raises(RuntimeError, match="shared PostgreSQL"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_provider_without_verified_restore() -> None:
    adapters = _fully_attested_adapters()
    adapters["news_evidence_storage"]._connection_factory.backup_restore_verified = False
    with pytest.raises(RuntimeError, match="production-durability"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_calendar_requires_both_read_and_ingest_providers_to_be_attested() -> None:
    class CalendarAdapter:
        def __init__(self):
            self._read_connection_factory = _SharedDurableProvider()
            self._ingest_connection_factory = _SharedDurableProvider()
    adapters = _fully_attested_adapters()
    adapters["economic_calendar_store"] = CalendarAdapter()
    adapters["economic_calendar_store"]._ingest_connection_factory.backup_restore_verified = False
    with pytest.raises(RuntimeError, match="production-durability"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_unverified_independent_worker_logins() -> None:
    adapters = _fully_attested_adapters()
    adapters["tenant_connection_timeframe_storage"].ready_for_production = False
    with pytest.raises(RuntimeError, match="tenant_connection_timeframe_storage"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_untrusted_membership_resolver() -> None:
    adapters = _fully_attested_adapters()
    adapters["tenant_membership_resolver"] = _AttestedAdapter()
    with pytest.raises(RuntimeError, match="trusted-membership"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_explicit_sqlite_path_even_if_marked(tmp_path) -> None:
    adapters = _fully_attested_adapters()
    adapters["tenant_state_storage"].database_path = tmp_path / "tenant-state.sqlite3"
    with pytest.raises(RuntimeError, match="SQLite fallback"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_sqlite_hidden_in_connection_provider(tmp_path) -> None:
    adapters = _fully_attested_adapters()
    adapters["tenant_state_storage"]._connection_factory.database_path = (
        tmp_path / "hidden-fallback.sqlite3"
    )
    with pytest.raises(RuntimeError, match="SQLite fallback"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_environment_flag_blocks_remote_startup_before_runtime_construction(monkeypatch) -> None:
    monkeypatch.setenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", "1")
    monkeypatch.delenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", raising=False)
    monkeypatch.delenv("CONTROLADOR_MARKET_DATA_PROVIDERS", raising=False)
    for name in (
        "CONTROLADOR_TENANT_FISCAL_POSTGRES_ENABLED",
        "CONTROLADOR_ASSISTANT_CONVERSATIONS_POSTGRES_ENABLED",
        "CONTROLADOR_MARKET_SNAPSHOT_POSTGRES_ENABLED",
        "CONTROLADOR_STRATEGY_TRIAL_POSTGRES_ENABLED",
        "CONTROLADOR_OPERATION_LEARNING_POSTGRES_ENABLED",
        "CONTROLADOR_ACCOUNT_TIMEFRAME_POSTGRES_ENABLED",
        "CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED",
        "CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED",
        "CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED",
        "CONTROLADOR_PROVIDER_CONNECTIONS_POSTGRES_ENABLED",
        "CONTROLADOR_DECISION_MEMORY_POSTGRES_ENABLED",
        "CONTROLADOR_TIMEFRAME_CYCLES_POSTGRES_ENABLED",
        "CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(RuntimeError, match="multi-tenant startup blocked"):
        StandaloneRuntime.from_environment()


def test_direct_runtime_constructor_cannot_bypass_multi_tenant_gate(monkeypatch) -> None:
    monkeypatch.setenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", "true")

    with pytest.raises(RuntimeError, match="multi-tenant startup blocked"):
        StandaloneRuntime()
