"""Fail-closed storage contract for multi-tenant deployments.

Local single-user SIMULAÇÃO is intentionally outside this gate. A remote
multi-tenant deployment must inject every classified tenant/owner repository;
a PostgreSQL adapter for only one module is not sufficient.
"""
from __future__ import annotations

from collections.abc import Mapping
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


def validate_multi_tenant_storage_gate(
    *,
    required: bool,
    configured_adapters: Mapping[str, Any] | None,
) -> None:
    """Reject remote multi-tenant startup unless every required store is injected.

    This checks presence only. Adapter correctness, PostgreSQL RLS, durability,
    backup/restore, trusted identity and worker recovery require independent
    runtime attestations and tests; this function does not certify them.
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
