from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from integration.tenant_oauth_state_vault import TenantOAuthStateVault
from integration.tenant_oauth_token_vault import TenantOAuthTokenVault
from integration.tenant_mt5_relay_onboarding import TenantMT5RelayTokenVault
from security.postgres_provider_credential_vaults import (
    PostgresMT5RelayTokenVault,
    PostgresOAuthStateVault,
    PostgresOAuthTokenVault,
)
from integration import standalone_runtime as standalone_runtime_module
from security.provider_credential_vault_factory import (
    build_provider_credential_vaults, load_postgres_connection_factory,
)


class Connections:
    def list_connections(self, owner):
        return []


class Cipher:
    def encrypt(self, plaintext, *, associated_data):
        return {"key_id": "fixture", "ciphertext": b"fixture"}

    def decrypt(self, ciphertext, *, key_id, associated_data):
        return b"{}"


def _postgres_factory():
    def factory():
        raise AssertionError("constructor must not open a database connection")
    factory.shared_database = True
    factory.production_durable = True
    return factory


def test_sqlite_backend_remains_default_and_constructs_all_enabled_vaults(tmp_path):
    vaults = build_provider_credential_vaults(
        runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=True,
        ctrader_cipher=Cipher(), backend="sqlite",
    )
    assert vaults.backend == "sqlite"
    assert isinstance(vaults.oauth_state, TenantOAuthStateVault)
    assert isinstance(vaults.oauth_tokens, TenantOAuthTokenVault)
    assert isinstance(vaults.mt5_relay_tokens, TenantMT5RelayTokenVault)
    assert (tmp_path / "tenant-ctrader-oauth-state.sqlite3").is_file()
    assert (tmp_path / "tenant-ctrader-oauth-tokens.sqlite3").is_file()
    assert (tmp_path / "tenant-mt5-relay-tokens.sqlite3").is_file()


def test_sqlite_backend_omits_disabled_ctrader_vaults(tmp_path):
    vaults = build_provider_credential_vaults(
        runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=False,
        backend="sqlite",
    )
    assert vaults.oauth_state is None
    assert vaults.oauth_tokens is None
    assert isinstance(vaults.mt5_relay_tokens, TenantMT5RelayTokenVault)


def test_postgres_backend_selects_all_vaults_without_sqlite_fallback(tmp_path):
    vaults = build_provider_credential_vaults(
        runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=True,
        ctrader_cipher=Cipher(), postgres_connection_factory=_postgres_factory(),
        postgres_worker_connection_factory=_postgres_factory(), backend="postgresql",
    )
    assert vaults.backend == "postgresql"
    assert isinstance(vaults.oauth_state, PostgresOAuthStateVault)
    assert isinstance(vaults.oauth_tokens, PostgresOAuthTokenVault)
    assert isinstance(vaults.mt5_relay_tokens, PostgresMT5RelayTokenVault)
    assert not (tmp_path / "tenant-ctrader-oauth-state.sqlite3").exists()
    assert not (tmp_path / "tenant-ctrader-oauth-tokens.sqlite3").exists()
    assert not (tmp_path / "tenant-mt5-relay-tokens.sqlite3").exists()


def test_postgres_backend_fails_closed_without_shared_durable_factory(tmp_path):
    with pytest.raises(RuntimeError, match="no shared connection factory"):
        build_provider_credential_vaults(
            runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=False,
            backend="postgresql",
        )
    not_shared = _postgres_factory()
    not_shared.shared_database = False
    with pytest.raises(RuntimeError, match="not attested as shared"):
        build_provider_credential_vaults(
            runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=False,
            postgres_connection_factory=not_shared, backend="postgresql",
        )
    not_durable = _postgres_factory()
    not_durable.production_durable = False
    with pytest.raises(RuntimeError, match="not attested as durable"):
        build_provider_credential_vaults(
            runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=False,
            postgres_connection_factory=not_durable, backend="postgresql",
        )
    assert not list(Path(tmp_path).glob("*.sqlite3"))


def test_postgres_ctrader_backend_requires_separate_refresh_worker_factory(tmp_path):
    with pytest.raises(RuntimeError, match="dedicated refresh-worker"):
        build_provider_credential_vaults(
            runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=True,
            ctrader_cipher=Cipher(), postgres_connection_factory=_postgres_factory(),
            backend="postgresql",
        )
    assert not list(Path(tmp_path).glob("*.sqlite3"))


def test_postgres_backend_rejects_reusing_application_factory_for_worker(tmp_path):
    shared_factory = _postgres_factory()
    with pytest.raises(RuntimeError, match="must be distinct"):
        build_provider_credential_vaults(
            runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=True,
            ctrader_cipher=Cipher(), postgres_connection_factory=shared_factory,
            postgres_worker_connection_factory=shared_factory, backend="postgresql",
        )
    assert not list(Path(tmp_path).glob("*.sqlite3"))


def test_postgres_backend_requires_kms_when_ctrader_is_enabled(tmp_path):
    with pytest.raises(RuntimeError, match="production KMS cipher"):
        build_provider_credential_vaults(
            runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=True,
            postgres_connection_factory=_postgres_factory(), backend="postgresql",
        )
    assert not list(Path(tmp_path).glob("*.sqlite3"))


def test_unknown_backend_is_rejected_without_creating_any_vault(tmp_path):
    with pytest.raises(ValueError, match="must be sqlite or postgresql"):
        build_provider_credential_vaults(
            runtime_dir=tmp_path, connections=Connections(), ctrader_enabled=False,
            backend="mysql",
        )
    assert not list(Path(tmp_path).glob("*.sqlite3"))



def test_postgres_connection_factory_loader_requires_explicit_attestation(monkeypatch):
    factory = _postgres_factory()
    monkeypatch.setitem(
        sys.modules, "credential_factory_fixture",
        SimpleNamespace(open_connection=factory),
    )
    assert load_postgres_connection_factory(
        "credential_factory_fixture:open_connection"
    ) is factory

    with pytest.raises(RuntimeError, match="module:callable"):
        load_postgres_connection_factory("credential_factory_fixture")
    with pytest.raises(RuntimeError, match="could not be loaded"):
        load_postgres_connection_factory("missing_credential_factory:open_connection")

    untrusted = _postgres_factory()
    untrusted.shared_database = False
    monkeypatch.setitem(
        sys.modules, "untrusted_credential_factory_fixture",
        SimpleNamespace(open_connection=untrusted),
    )
    with pytest.raises(RuntimeError, match="not attested as shared"):
        load_postgres_connection_factory(
            "untrusted_credential_factory_fixture:open_connection"
        )



def test_standalone_runtime_bootstrap_requires_and_passes_postgres_factory(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_PROVIDER_CREDENTIAL_BACKEND", "postgresql")
    monkeypatch.delenv("CONTROLADOR_PROVIDER_CREDENTIAL_CONNECTION_FACTORY", raising=False)
    with pytest.raises(RuntimeError, match="CONNECTION_FACTORY"):
        standalone_runtime_module.StandaloneRuntime.from_environment()

    factory = _postgres_factory()
    worker_factory = _postgres_factory()
    monkeypatch.setenv(
        "CONTROLADOR_PROVIDER_CREDENTIAL_CONNECTION_FACTORY",
        "deployment_provider_db:open_connection",
    )
    monkeypatch.setenv(
        "CONTROLADOR_PROVIDER_CREDENTIAL_WORKER_CONNECTION_FACTORY",
        "deployment_provider_db:open_worker_connection",
    )
    monkeypatch.setattr(
        standalone_runtime_module, "load_postgres_connection_factory",
        lambda specification: (
            worker_factory if "WORKER_" in specification.upper() else factory
        ),
    )

    def fake_init(self, **kwargs):
        self.provider_credential_backend = kwargs["provider_credential_backend"]
        self.provider_credential_connection_factory = kwargs["provider_credential_connection_factory"]
        self.provider_credential_worker_connection_factory = kwargs["provider_credential_worker_connection_factory"]

    monkeypatch.setattr(
        standalone_runtime_module.StandaloneRuntime, "__init__", fake_init
    )
    runtime = standalone_runtime_module.StandaloneRuntime.from_environment()
    assert runtime.provider_credential_backend == "postgresql"
    assert runtime.provider_credential_connection_factory is factory
    assert runtime.provider_credential_worker_connection_factory is worker_factory
