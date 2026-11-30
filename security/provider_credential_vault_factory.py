"""Atomic backend selection for the three provider credential vaults.

SQLite remains the default. PostgreSQL selection requires one injected shared,
durable connection factory and never falls back to SQLite.
"""
from __future__ import annotations

import importlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from integration.tenant_oauth_state_vault import TenantOAuthStateVault
from integration.tenant_oauth_token_vault import TenantOAuthTokenVault
from integration.tenant_mt5_relay_onboarding import TenantMT5RelayTokenVault
from security.postgres_provider_credential_vaults import (
    PostgresMT5RelayTokenVault,
    PostgresOAuthStateVault,
    PostgresOAuthTokenVault,
)


def load_postgres_connection_factory(specification: str) -> Any:
    """Load a trusted deployment factory using module:callable configuration."""
    if not isinstance(specification, str) or not specification.strip() or ":" not in specification:
        raise RuntimeError(
            "CONTROLADOR_PROVIDER_CREDENTIAL_CONNECTION_FACTORY must be module:callable"
        )
    module_name, attribute_name = specification.strip().split(":", 1)
    if not module_name or not attribute_name or "." in attribute_name:
        raise RuntimeError("provider credential connection factory reference is invalid")
    try:
        module = importlib.import_module(module_name)
        factory = getattr(module, attribute_name)
    except Exception as exc:
        raise RuntimeError("provider credential connection factory could not be loaded") from exc
    if not callable(factory):
        raise RuntimeError("provider credential connection factory is not callable")
    if getattr(factory, "shared_database", False) is not True:
        raise RuntimeError("provider credential connection factory is not attested as shared")
    if getattr(factory, "production_durable", False) is not True:
        raise RuntimeError("provider credential connection factory is not attested as durable")
    return factory


@dataclass(frozen=True)
class ProviderCredentialVaults:
    backend: str
    oauth_state: Any | None
    oauth_tokens: Any | None
    mt5_relay_tokens: Any


def build_provider_credential_vaults(
    *,
    runtime_dir: str | Path,
    connections: Any,
    ctrader_enabled: bool,
    ctrader_cipher: Any | None = None,
    postgres_connection_factory: Any | None = None,
    postgres_worker_connection_factory: Any | None = None,
    backend: str | None = None,
) -> ProviderCredentialVaults:
    """Construct all enabled credential vaults from one backend atomically."""
    selected = (backend or os.getenv("CONTROLADOR_PROVIDER_CREDENTIAL_BACKEND", "sqlite")).strip().lower()
    if selected not in {"sqlite", "postgresql"}:
        raise ValueError("CONTROLADOR_PROVIDER_CREDENTIAL_BACKEND must be sqlite or postgresql")
    if connections is None or not callable(getattr(connections, "list_connections", None)):
        raise ValueError("trusted tenant provider connection registry is required")
    root = Path(runtime_dir)
    root.mkdir(parents=True, exist_ok=True)

    if ctrader_enabled and (
        ctrader_cipher is None
        or not callable(getattr(ctrader_cipher, "encrypt", None))
        or not callable(getattr(ctrader_cipher, "decrypt", None))
    ):
        raise RuntimeError("cTrader credential vault requires the production KMS cipher")

    if selected == "sqlite":
        if ctrader_enabled:
            state_vault = TenantOAuthStateVault(
                root / "tenant-ctrader-oauth-state.sqlite3", connections
            )
            token_vault = TenantOAuthTokenVault(
                root / "tenant-ctrader-oauth-tokens.sqlite3", connections, ctrader_cipher
            )
        else:
            state_vault = token_vault = None
        relay_vault = TenantMT5RelayTokenVault(
            root / "tenant-mt5-relay-tokens.sqlite3", connections
        )
        return ProviderCredentialVaults(selected, state_vault, token_vault, relay_vault)

    if not callable(postgres_connection_factory):
        raise RuntimeError(
            "PostgreSQL credential backend selected but no shared connection factory was injected"
        )
    if getattr(postgres_connection_factory, "shared_database", False) is not True:
        raise RuntimeError("PostgreSQL credential connection factory is not attested as shared")
    if getattr(postgres_connection_factory, "production_durable", False) is not True:
        raise RuntimeError("PostgreSQL credential connection factory is not attested as durable")

    if ctrader_enabled:
        if not callable(postgres_worker_connection_factory):
            raise RuntimeError(
                "PostgreSQL cTrader vault requires a dedicated refresh-worker connection factory"
            )
        if postgres_worker_connection_factory is postgres_connection_factory:
            raise RuntimeError("PostgreSQL refresh-worker factory must be distinct from the application factory")
        if getattr(postgres_worker_connection_factory, "shared_database", False) is not True:
            raise RuntimeError("PostgreSQL refresh-worker factory is not attested as shared")
        if getattr(postgres_worker_connection_factory, "production_durable", False) is not True:
            raise RuntimeError("PostgreSQL refresh-worker factory is not attested as durable")
        state_vault = PostgresOAuthStateVault(postgres_connection_factory, connections)
        token_vault = PostgresOAuthTokenVault(
            postgres_connection_factory, connections, ctrader_cipher,
            refresh_worker_connection_factory=postgres_worker_connection_factory,
        )
    else:
        state_vault = token_vault = None
    relay_vault = PostgresMT5RelayTokenVault(postgres_connection_factory, connections)
    return ProviderCredentialVaults(selected, state_vault, token_vault, relay_vault)
