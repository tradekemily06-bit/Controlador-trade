from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from security.backup_restore_attestation import canonical_attestation_bytes

from integration.standalone_runtime import StandaloneRuntime
from security.postgres_tenant_context import (
    BoundPostgresTenantAssertionConnectionFactory,
    PostgresTenantAssertionConnectionFactory,
)
from integration.multitenant_storage_gate import (
    REQUIRED_MULTI_TENANT_STORES,
    validate_multi_tenant_storage_gate,
)


def test_local_simulation_does_not_require_remote_storage_adapters() -> None:
    validate_multi_tenant_storage_gate(required=False, configured_adapters={})


def test_multi_tenant_gate_consumes_one_proof_once_for_shared_provider() -> None:
    adapters = _fully_attested_adapters()
    shared_provider = _SharedDurableProvider()

    class ProviderWrapper:
        def __init__(self, underlying):
            self._connection_factory = underlying

        @property
        def shared_database(self):
            return self._connection_factory.shared_database

        @property
        def production_durable(self):
            return self._connection_factory.production_durable

        @property
        def backup_restore_attestation(self):
            return self._connection_factory.backup_restore_attestation

        @property
        def backup_restore_public_keys(self):
            return self._connection_factory.backup_restore_public_keys

        def consume_backup_restore_attestation(self, verified):
            return self._connection_factory.consume_backup_restore_attestation(verified)

    for name, adapter in adapters.items():
        if name == "economic_calendar_store":
            adapter._read_connection_factory = ProviderWrapper(shared_provider)
            adapter._ingest_connection_factory = ProviderWrapper(shared_provider)
        else:
            adapter._connection_factory = ProviderWrapper(shared_provider)

    validate_multi_tenant_storage_gate(
        required=True,
        configured_adapters=adapters,
    )
    assert len(shared_provider._consumed_attestations) == 1


def test_multi_tenant_gate_consumes_once_across_distinct_logins_to_same_database() -> None:
    adapters = _fully_attested_adapters()
    providers = []
    canonical_proof = _SharedDurableProvider()
    for adapter in adapters.values():
        for attribute in ("_connection_factory", "_read_connection_factory", "_ingest_connection_factory"):
            provider = getattr(adapter, attribute, None)
            if provider is not None:
                provider.database_host = "shared-postgres.test"
                provider.database_name = "controlador-test"
                provider.backup_restore_attestation = canonical_proof.backup_restore_attestation
                provider.backup_restore_public_keys = canonical_proof.backup_restore_public_keys
                providers.append(provider)

    validate_multi_tenant_storage_gate(
        required=True,
        configured_adapters=adapters,
    )
    # Each fake provider has its own in-memory test counter, but all represent
    # the same host/database. Only one proof consumption is permitted per DB.
    assert sum(len(provider._consumed_attestations) for provider in providers) == 1


def test_multi_tenant_gate_rejects_conflicting_restore_proofs_for_same_database() -> None:
    adapters = _fully_attested_adapters()
    conflicting_proof = _SharedDurableProvider()
    for adapter in adapters.values():
        for attribute in ("_connection_factory", "_read_connection_factory", "_ingest_connection_factory"):
            provider = getattr(adapter, attribute, None)
            if provider is not None:
                provider.database_host = "shared-postgres.test"
                provider.database_name = "controlador-test"
    # One login presents a different signed proof for the same physical DB.
    conflicting_provider = adapters["news_evidence_storage"]._connection_factory
    conflicting_provider.backup_restore_attestation = conflicting_proof.backup_restore_attestation
    conflicting_provider.backup_restore_public_keys = conflicting_proof.backup_restore_public_keys
    with pytest.raises(RuntimeError, match="production-durability"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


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

    def __init__(self):
        self.database_host = "shared-postgres.test"
        self.database_name = "controlador-test"
        now = datetime.now(timezone.utc)
        payload = {
            "attestation_id": "test-restore-proof",
            "backup_id": "test-backup",
            "backup_object_version": "version-1",
            "backup_sha256": "a" * 64,
            "evidence_reference": "test://isolated-restore/evidence",
            "evidence_sha256": "b" * 64,
            "expires_at": (now + timedelta(days=1)).isoformat(),
            "issued_at": (now - timedelta(minutes=1)).isoformat(),
            "restore_completed_at": (now - timedelta(minutes=2)).isoformat(),
            "restore_succeeded": True,
            "restore_target_database_id": "isolated-test-restore",
            "schema_version": "test-schema-v1",
            "signer_key_id": "test-backup-key",
            "source_database_id": f"{self.database_host}/{self.database_name}",
            "source_system_identifier": "1001",
            "restore_system_identifier": "2002",
            "security_inventory_sha256": "c" * 64,
        }
        private_key = Ed25519PrivateKey.generate()
        signature = private_key.sign(canonical_attestation_bytes(payload))
        self.backup_restore_attestation = {
            "payload": payload,
            "signature": base64.b64encode(signature).decode("ascii"),
        }
        self.backup_restore_public_keys = {
            "test-backup-key": private_key.public_key()
        }
        self._consumed_attestations = set()

    def __call__(self):
        raise AssertionError("restore-attestation test provider must not open a database connection")

    def get_database_system_identifier(self):
        return "1001"

    def consume_backup_restore_attestation(self, verified):
        identity = (verified.attestation_id, verified.payload_sha256)
        if any(item[0] == verified.attestation_id for item in self._consumed_attestations):
            return False
        self._consumed_attestations.add(identity)
        return True


def test_multi_tenant_gate_accepts_bound_service_news_provider_restore_attestation() -> None:
    adapters = _fully_attested_adapters()
    provider = _SharedDurableProvider()

    class ServiceSigner:
        def issue(self, *, tenant_id: str, subject_id: str) -> str:
            return f"{tenant_id}.{subject_id}"

    request_scoped = PostgresTenantAssertionConnectionFactory(provider)
    bound = BoundPostgresTenantAssertionConnectionFactory(
        request_scoped,
        ServiceSigner(),
        tenant_id="news-service-tenant",
        subject_id="news-service-subject",
    )

    class NewsEvidenceAdapter:
        connection_factory = bound

    canonical = adapters["tenant_fiscal_storage"]._connection_factory
    provider.backup_restore_attestation = canonical.backup_restore_attestation
    provider.backup_restore_public_keys = canonical.backup_restore_public_keys
    adapters["news_evidence_storage"] = NewsEvidenceAdapter()
    validate_multi_tenant_storage_gate(required=True, configured_adapters=adapters)
    assert len(adapters["tenant_fiscal_storage"]._connection_factory._consumed_attestations) == 1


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
    providers = []
    for adapter in adapters.values():
        for attribute in (
            "_connection_factory",
            "_read_connection_factory",
            "_ingest_connection_factory",
        ):
            provider = getattr(adapter, attribute, None)
            if provider is not None:
                providers.append(provider)
    # Every login to the same physical database must present the same signed
    # restore proof; independently minted proofs are intentionally rejected.
    canonical = providers[0]
    for provider in providers[1:]:
        provider.backup_restore_attestation = canonical.backup_restore_attestation
        provider.backup_restore_public_keys = canonical.backup_restore_public_keys
    return adapters


def test_multi_tenant_gate_accepts_only_explicit_shared_durable_adapters() -> None:
    validate_multi_tenant_storage_gate(
        required=True,
        configured_adapters=_fully_attested_adapters(),
    )


def test_late_invalid_adapter_does_not_consume_any_restore_proof() -> None:
    adapters = _fully_attested_adapters()
    adapters["tenant_membership_resolver"].trusted_membership = False
    providers = []
    for adapter in adapters.values():
        for attribute in (
            "_connection_factory",
            "_read_connection_factory",
            "_ingest_connection_factory",
        ):
            provider = getattr(adapter, attribute, None)
            if provider is not None:
                providers.append(provider)

    with pytest.raises(RuntimeError, match="tenant_membership_resolver"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )

    assert providers
    assert all(provider._consumed_attestations == set() for provider in providers)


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


def test_multi_tenant_gate_rejects_restore_proof_for_different_database() -> None:
    adapters = _fully_attested_adapters()
    adapters["news_evidence_storage"]._connection_factory.database_name = "other-database"
    with pytest.raises(RuntimeError, match="production-durability"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_provider_without_concrete_database_identity() -> None:
    adapters = _fully_attested_adapters()
    provider = adapters["news_evidence_storage"]._connection_factory
    del provider.database_host
    del provider.database_name
    with pytest.raises(RuntimeError, match="production-durability"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_provider_with_invalid_signed_restore_proof() -> None:
    adapters = _fully_attested_adapters()
    adapters["news_evidence_storage"]._connection_factory.backup_restore_attestation["signature"] = base64.b64encode(b"\x00" * 64).decode("ascii")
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
    provider = adapters["economic_calendar_store"]._ingest_connection_factory
    provider.backup_restore_attestation["payload"]["restore_succeeded"] = False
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


def test_direct_runtime_constructor_cannot_bypass_multi_tenant_gate(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "local-test-user")
    monkeypatch.setenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", "1")
    with pytest.raises(RuntimeError, match="multi-tenant startup blocked"):
        StandaloneRuntime(runtime_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_remote_access_flag_alone_cannot_bypass_multi_tenant_storage_gate(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "local-test-user")
    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "1")
    monkeypatch.delenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", raising=False)
    with pytest.raises(RuntimeError, match="multi-tenant startup blocked"):
        StandaloneRuntime(runtime_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_remote_startup_requires_provider_neutral_secret_manager_injection(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "1")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DSN", "host=placeholder dbname=controlador user=app sslmode=verify-full")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE", "1")
    with pytest.raises(RuntimeError, match="host-injected secret manager resolver"):
        StandaloneRuntime.from_environment()


def test_remote_startup_requires_oidc_issuer_audience_and_jwks(monkeypatch):
    class SecretResolver:
        def resolve(self, context, reference):
            raise AssertionError("secret resolution must not occur during startup")

    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "1")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_DSN", "host=placeholder dbname=controlador user=app sslmode=verify-full")
    monkeypatch.setenv("CONTROLADOR_POSTGRES_SHARED_DATABASE", "1")
    monkeypatch.delenv("CONTROLADOR_OIDC_ISSUER", raising=False)
    monkeypatch.delenv("CONTROLADOR_OIDC_AUDIENCE", raising=False)
    monkeypatch.delenv("CONTROLADOR_OIDC_JWKS_URL", raising=False)
    with pytest.raises(RuntimeError, match="verified OIDC issuer, audience and JWKS"):
        StandaloneRuntime.from_environment(
            provider_secret_resolver=SecretResolver(),
            provider_adapter_factories={"host-provider": lambda credentials: object()},
        )


def test_device_push_delivery_gate_rejects_missing_real_device_dependencies(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_PUSH_DELIVERY_REQUIRED", "1")
    with pytest.raises(RuntimeError, match="device push delivery blocked"):
        StandaloneRuntime()


def test_device_push_gate_accepts_only_durable_receipt_and_explicit_owner_callbacks():
    from integration.standalone_runtime import _validate_push_delivery_gate

    class Sink:
        def send(self, notification):
            return {"provider_accepted": True}

    class SubscriptionRegistry:
        production_durable = True

    class ReceiptService:
        def verify_readiness(self):
            return {
                "backend_durable": True,
                "encryption_key_available": True,
            }

    callback = lambda *args, **kwargs: True
    _validate_push_delivery_gate(
        required=True,
        notification_sink=Sink(),
        owner_provider=callback,
        owner_validator=callback,
        owner_outbox_factory=callback,
        subscription_registry=SubscriptionRegistry(),
        public_key_provider=lambda: "public-key",
        receipt_service=ReceiptService(),
        receipt_context_provider=callback,
        receipt_context_validator=callback,
        allowed_origin="https://app.example.test",
    )

def test_multi_tenant_gate_rejects_restore_proof_for_another_live_cluster():
    adapters = _fully_attested_adapters()
    adapters["news_evidence_storage"]._connection_factory.get_database_system_identifier = (
        lambda: "9999"
    )
    with pytest.raises(RuntimeError, match="production-durability"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )


def test_multi_tenant_gate_rejects_provider_without_live_cluster_identity():
    adapters = _fully_attested_adapters()
    provider = adapters["news_evidence_storage"]._connection_factory
    provider.get_database_system_identifier = None
    with pytest.raises(RuntimeError, match="production-durability"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )

def test_multi_tenant_gate_checks_each_distinct_login_cluster_even_for_same_host_database():
    adapters = _fully_attested_adapters()
    providers = []
    for adapter in adapters.values():
        for attribute in ("_connection_factory", "_read_connection_factory", "_ingest_connection_factory"):
            provider = getattr(adapter, attribute, None)
            if provider is not None:
                providers.append(provider)
    providers[-1].get_database_system_identifier = lambda: "9999"
    for provider in providers:
        provider.backup_restore_attestation = adapters["tenant_fiscal_storage"]._connection_factory.backup_restore_attestation
        provider.backup_restore_public_keys = adapters["tenant_fiscal_storage"]._connection_factory.backup_restore_public_keys
    with pytest.raises(RuntimeError, match="production-durability"):
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters=adapters,
        )
