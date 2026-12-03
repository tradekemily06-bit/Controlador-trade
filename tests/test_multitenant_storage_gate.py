from __future__ import annotations

import pytest

from integration.multitenant_storage_gate import (
    REQUIRED_MULTI_TENANT_STORES,
    validate_multi_tenant_storage_gate,
)


class Provider:
    shared_database = True
    production_durable = True
    backup_restore_verified = True


class Adapter:
    def __init__(self):
        self._connection_factory = Provider()


class Membership(Adapter):
    trusted_membership = True


class Worker(Adapter):
    ready_for_production = True


class Calendar:
    def __init__(self):
        self._read_connection_factory = Provider()
        self._ingest_connection_factory = Provider()


def valid_adapters():
    result = {name: Adapter() for name in REQUIRED_MULTI_TENANT_STORES}
    result["economic_calendar_store"] = Calendar()
    result["tenant_membership_resolver"] = Membership()
    result["tenant_connection_timeframe_storage"] = Worker()
    return result


def test_local_simulation_is_outside_remote_storage_gate():
    validate_multi_tenant_storage_gate(required=False, configured_adapters={})


def test_gate_rejects_missing_adapters_and_names_missing_stores():
    with pytest.raises(RuntimeError, match="SQLite fallback forbidden") as error:
        validate_multi_tenant_storage_gate(
            required=True, configured_adapters={"assistant_conversation_storage": Adapter()}
        )
    assert "tenant_oauth_token_storage" in str(error.value)
    assert "tenant_notification_outbox" in str(error.value)


def test_gate_accepts_only_independently_attested_providers():
    validate_multi_tenant_storage_gate(required=True, configured_adapters=valid_adapters())


def test_gate_rejects_wrapper_self_attestation():
    adapters = valid_adapters()
    adapters["news_evidence_storage"] = type(
        "Spoofed", (), {"shared_database": True, "production_durable": True}
    )()
    with pytest.raises(RuntimeError, match="news_evidence_storage"):
        validate_multi_tenant_storage_gate(required=True, configured_adapters=adapters)


def test_gate_rejects_provider_without_verified_restore():
    adapters = valid_adapters()
    adapters["news_evidence_storage"]._connection_factory.backup_restore_verified = False
    with pytest.raises(RuntimeError, match="news_evidence_storage"):
        validate_multi_tenant_storage_gate(required=True, configured_adapters=adapters)


def test_calendar_requires_both_read_and_ingest_attestations():
    adapters = valid_adapters()
    adapters["economic_calendar_store"]._ingest_connection_factory.backup_restore_verified = False
    with pytest.raises(RuntimeError, match="economic_calendar_store"):
        validate_multi_tenant_storage_gate(required=True, configured_adapters=adapters)


def test_gate_rejects_sqlite_hidden_in_provider(tmp_path):
    adapters = valid_adapters()
    adapters["tenant_state_storage"]._connection_factory.database_path = (
        tmp_path / "hidden.sqlite3"
    )
    with pytest.raises(RuntimeError, match="tenant_state_storage"):
        validate_multi_tenant_storage_gate(required=True, configured_adapters=adapters)


def test_gate_rejects_untrusted_membership():
    adapters = valid_adapters()
    adapters["tenant_membership_resolver"] = Adapter()
    with pytest.raises(RuntimeError, match="tenant_membership_resolver"):
        validate_multi_tenant_storage_gate(required=True, configured_adapters=adapters)


def test_gate_rejects_worker_without_restricted_login_verification():
    adapters = valid_adapters()
    adapters["tenant_connection_timeframe_storage"].ready_for_production = False
    with pytest.raises(RuntimeError, match="tenant_connection_timeframe_storage"):
        validate_multi_tenant_storage_gate(required=True, configured_adapters=adapters)


def test_direct_runtime_constructor_cannot_bypass_enabled_storage_gate(monkeypatch, tmp_path):
    from integration.standalone_runtime import StandaloneRuntime

    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "local-test-user")
    monkeypatch.setenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", "1")
    with pytest.raises(RuntimeError, match="multi-tenant startup blocked"):
        StandaloneRuntime(runtime_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []
