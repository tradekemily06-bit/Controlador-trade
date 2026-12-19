"""Fail-closed storage contract for multi-tenant deployments.

Local single-user SIMULAÇÃO is intentionally outside this gate. A remote
multi-tenant deployment must inject every classified tenant/owner repository;
a PostgreSQL adapter for only one module is not sufficient.
"""
from __future__ import annotations

from collections.abc import Mapping
from os import fspath
from typing import Any

from security.backup_restore_attestation import verify_backup_restore_attestation


REQUIRED_MULTI_TENANT_STORES = (
    "tenant_fiscal_storage",
    "assistant_conversation_storage",
    "tenant_market_snapshot_storage",
    "tenant_strategy_trial_storage",
    "tenant_operation_learning_storage",
    "tenant_connection_timeframe_storage",
    "market_timeframe_storage",
    "economic_calendar_store",
    "tenant_state_storage",
    "tenant_provider_connection_storage",
    "tenant_decision_memory_storage",
    "tenant_timeframe_cycle_storage",
    "news_evidence_storage",
    "tenant_notification_outbox",
    "tenant_oauth_state_storage",
    "tenant_oauth_token_storage",
    "tenant_mt5_relay_token_storage",
    "tenant_tradingview_webhook_storage",
    "tenant_tradingview_alert_storage",
    "tenant_signal_evidence_storage",
    "tenant_membership_resolver",
)


def _attested_providers(name: str, adapter: Any) -> tuple[Any, ...]:
    """Return every backing provider that must be independently attested."""
    if name == "economic_calendar_store":
        # Calendar reads and ingestion use different PostgreSQL identities.
        providers = (
            getattr(adapter, "_read_connection_factory", None),
            getattr(adapter, "_ingest_connection_factory", None),
        )
        return providers if all(provider is not None for provider in providers) else ()
    for attribute in ("_connection_factory", "connection_factory", "_factory"):
        provider = getattr(adapter, attribute, None)
        if provider is not None:
            return (provider,)
    return ()


def _attestation_provider_identity(provider: Any) -> tuple[str, ...]:
    """Deduplicate wrappers and separate logins that target the same DB."""
    current = provider
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        nested = next(
            (
                getattr(current, attribute, None)
                for attribute in ("_connection_factory", "connection_factory", "_factory")
                if getattr(current, attribute, None) is not None
            ),
            None,
        )
        if nested is None or id(nested) in visited:
            break
        current = nested
    host = getattr(current, "database_host", None)
    database = getattr(current, "database_name", None)
    if isinstance(host, str) and host.strip() and isinstance(database, str) and database.strip():
        return ("postgresql", host.strip().lower(), database.strip())
    return ("object", str(id(current)))


def _provider_instance_key(provider: Any) -> int:
    """Return the identity of the unwrapped factory, not merely its DSN label."""
    current = provider
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        nested = next(
            (
                getattr(current, attribute, None)
                for attribute in ("_connection_factory", "connection_factory", "_factory")
                if getattr(current, attribute, None) is not None
            ),
            None,
        )
        if nested is None or id(nested) in visited:
            break
        current = nested
    return id(current)


def _provider_database_system_identifier(provider: Any) -> str | None:
    """Read the live cluster identity from the unwrapped PostgreSQL factory."""
    current = provider
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        nested = next(
            (
                getattr(current, attribute, None)
                for attribute in ("_connection_factory", "connection_factory", "_factory")
                if getattr(current, attribute, None) is not None
            ),
            None,
        )
        if nested is None or id(nested) in visited:
            break
        current = nested
    probe = getattr(current, "get_database_system_identifier", None)
    if not callable(probe):
        return None
    value = probe()
    if (
        isinstance(value, bool)
        or not isinstance(value, (str, int))
        or not str(value).isdigit()
        or int(value) <= 0
    ):
        return None
    return str(int(value))


def _provider_database_identity(provider: Any) -> tuple[str, str] | None:
    """Return the concrete host/database identity behind a provider wrapper."""
    current = provider
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        nested = next(
            (
                getattr(current, attribute, None)
                for attribute in ("_connection_factory", "connection_factory", "_factory")
                if getattr(current, attribute, None) is not None
            ),
            None,
        )
        if nested is None or id(nested) in visited:
            break
        current = nested
    host = getattr(current, "database_host", None)
    database = getattr(current, "database_name", None)
    if (
        not isinstance(host, str) or not host.strip()
        or not isinstance(database, str) or not database.strip()
    ):
        return None
    return host.strip().lower(), database.strip()


def _is_sqlite_fallback(adapter: Any, providers: tuple[Any, ...] = ()) -> bool:
    """Reject SQLite paths on adapters, wrappers, and their backing providers."""
    pending = [adapter, *providers]
    visited: set[int] = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in visited:
            continue
        visited.add(id(current))
        for attribute in ("database_path", "db_path", "_db_path", "path"):
            value = getattr(current, attribute, None)
            if value is None:
                continue
            try:
                candidate = fspath(value)
            except TypeError:
                continue
            if isinstance(candidate, str) and candidate.lower().endswith(
                (".sqlite", ".sqlite3", ".db")
            ):
                return True
        # Inspect only known connection-wrapper links; do not walk arbitrary
        # object graphs or infer storage from unrelated application attributes.
        for attribute in ("_connection_factory", "connection_factory", "_factory"):
            nested = getattr(current, attribute, None)
            if nested is not None and nested is not current:
                pending.append(nested)
    return False


def validate_multi_tenant_storage_gate(
    *,
    required: bool,
    configured_adapters: Mapping[str, Any] | None,
) -> None:
    """Reject remote startup unless every adapter proves shared durable storage.

    Local single-user SIMULAÇÃO remains outside this gate. Remote adapters must
    either expose the provider attestations themselves or retain the explicitly
    attested connection factory used by the PostgreSQL adapter. Presence alone
    is never treated as evidence of durability or tenant-safe shared storage.
    """
    if not required:
        return

    configured = configured_adapters or {}
    missing = [
        name for name in REQUIRED_MULTI_TENANT_STORES
        if configured.get(name) is None
    ]
    if missing:
        raise RuntimeError(
            "multi-tenant startup blocked: missing explicit tenant/owner "
            "storage adapters (SQLite fallback forbidden): " + ", ".join(missing)
        )

    invalid = []
    # Preflight every adapter and signature before consuming any one-time
    # deployment proof. A late invalid adapter must not burn proofs belonging
    # to otherwise healthy adapters and make a corrected retry impossible.
    pending_consumptions: dict[
        tuple[str, ...], tuple[Any, Any, str]
    ] = {}
    live_cluster_identities: dict[int, str | None] = {}
    for name in REQUIRED_MULTI_TENANT_STORES:
        adapter = configured[name]
        providers = _attested_providers(name, adapter)
        # Trust every backing connection factory, not a wrapper's self-reported
        # flags. The production factory derives durability from a signed
        # backup/restore attestation, not from configuration presence.
        shared = bool(providers) and all(
            getattr(provider, "shared_database", False) is True
            for provider in providers
        )
        durable = bool(providers)
        if durable:
            for provider in providers:
                try:
                    verified = verify_backup_restore_attestation(
                        getattr(provider, "backup_restore_attestation", None),
                        trusted_public_keys=getattr(provider, "backup_restore_public_keys", {}),
                    )
                    consume = getattr(provider, "consume_backup_restore_attestation", None)
                    database_identity = _provider_database_identity(provider)
                    expected_source_identity = (
                        f"{database_identity[0]}/{database_identity[1]}"
                        if database_identity is not None else None
                    )
                    if (
                        expected_source_identity is None
                        or verified.source_database_id != expected_source_identity
                    ):
                        durable = False
                        break
                    provider_identity = _attestation_provider_identity(provider)
                    provider_instance_key = _provider_instance_key(provider)
                    if provider_instance_key not in live_cluster_identities:
                        live_cluster_identities[provider_instance_key] = (
                            _provider_database_system_identifier(provider)
                        )
                    if (
                        live_cluster_identities[provider_instance_key] is None
                        or verified.source_system_identifier
                        != live_cluster_identities[provider_instance_key]
                    ):
                        durable = False
                        break
                    previous = pending_consumptions.get(provider_identity)
                    if previous is None:
                        if not callable(consume):
                            durable = False
                            break
                        pending_consumptions[provider_identity] = (
                            provider, verified, verified.payload_sha256
                        )
                    elif previous[2] != verified.payload_sha256:
                        # Different proofs for the same physical database are
                        # an inconsistent deployment, not a second valid use.
                        durable = False
                        break
                except Exception:
                    durable = False
                    break
                if getattr(provider, "production_durable", False) is not True:
                    durable = False
                    break
        if name == "tenant_membership_resolver":
            trusted = getattr(adapter, "trusted_membership", False) is True
        elif name == "tenant_connection_timeframe_storage":
            # The shared store is not production-ready until its separate
            # restricted claim and data worker logins have passed live catalog
            # and privilege verification during initialize_schema().
            trusted = getattr(adapter, "ready_for_production", False) is True
        else:
            trusted = True
        if (
            not shared
            or not durable
            or not trusted
            or _is_sqlite_fallback(adapter, providers)
        ):
            invalid.append(name)

    if invalid:
        raise RuntimeError(
            "multi-tenant startup blocked: adapters lack explicit shared "
            "PostgreSQL or production-durability signed backup/restore "
            "evidence or trusted-membership "
            "attestation (SQLite fallback forbidden): " + ", ".join(invalid)
        )

    # Consume only after the complete adapter set passed preflight. The
    # persistent PostgreSQL registry still rejects reuse across process starts.
    for provider, verified, _digest in pending_consumptions.values():
        if provider.consume_backup_restore_attestation(verified) is not True:
            raise RuntimeError(
                "multi-tenant startup blocked: backup/restore attestation "
                "was already consumed or could not be registered"
            )
