"""Fail-closed storage contract for multi-tenant deployments.

Local single-user SIMULAÇÃO is intentionally outside this gate. A remote
multi-tenant deployment must inject every classified tenant/owner repository;
a PostgreSQL adapter for only one module is not sufficient.
"""
from __future__ import annotations

from collections.abc import Mapping
from os import fspath
from typing import Any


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


def _attested_provider(adapter: Any) -> Any:
    """Return the adapter's explicit shared-provider attestation, if present."""
    for attribute in ("_connection_factory", "connection_factory", "_factory"):
        provider = getattr(adapter, attribute, None)
        if provider is not None:
            return provider
    return None


def _is_sqlite_fallback(adapter: Any) -> bool:
    """Reject adapters that expose a local SQLite file as their backing store."""
    for attribute in ("database_path", "db_path", "_db_path", "path"):
        value = getattr(adapter, attribute, None)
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
    for name in REQUIRED_MULTI_TENANT_STORES:
        adapter = configured[name]
        provider = _attested_provider(adapter)
        # Trust the backing connection factory, not a wrapper's self-reported
        # flags. The production factory derives these values from a signed
        # backup/restore attestation, not from configuration presence.
        shared = provider is not None and getattr(provider, "shared_database", False) is True
        durable = (
            provider is not None
            and getattr(provider, "production_durable", False) is True
            and getattr(provider, "backup_restore_verified", False) is True
        )
        if name == "tenant_membership_resolver":
            trusted = getattr(adapter, "trusted_membership", False) is True
        else:
            trusted = True
        if (
            not shared
            or not durable
            or not trusted
            or _is_sqlite_fallback(adapter)
        ):
            invalid.append(name)

    if invalid:
        raise RuntimeError(
            "multi-tenant startup blocked: adapters lack explicit shared "
            "PostgreSQL, production-durability or trusted-membership "
            "attestation (SQLite fallback forbidden): " + ", ".join(invalid)
        )
