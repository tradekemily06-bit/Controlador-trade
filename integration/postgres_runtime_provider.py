"""Environment-configured PostgreSQL provider for StandaloneRuntime.

The two acknowledgement flags below are operator assertions required by the
existing adapter constructors. They are not independent proof of durability,
tenant isolation, backup coverage or production readiness; readiness remains
fail-closed until a separately verified report exists.
"""
from __future__ import annotations

import os
from urllib.parse import parse_qs, urlsplit
from typing import Any


_TRUE = {"1", "true", "yes"}


def _enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUE


class PostgresConnectionFactory:
    """Small psycopg 3 connection factory that never exposes its DSN in repr."""

    def __init__(
        self,
        dsn: str,
        *,
        connect_timeout: int = 5,
        shared_database_acknowledged: bool = False,
        durability_acknowledged: bool = False,
        allow_insecure_local: bool = False,
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("PostgreSQL DSN is required")
        if not shared_database_acknowledged or not durability_acknowledged:
            raise RuntimeError(
                "PostgreSQL adapters require explicit shared-database and durability acknowledgements"
            )
        if isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int) or not 1 <= connect_timeout <= 30:
            raise ValueError("connect_timeout must be between 1 and 30 seconds")

        parsed = urlsplit(dsn.strip())
        if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname:
            raise ValueError("PostgreSQL DSN must be a postgresql:// URI")
        if parsed.username is None or parsed.password is None or not parsed.path.strip("/"):
            raise ValueError("PostgreSQL DSN must include username, password and database")
        sslmode = parse_qs(parsed.query).get("sslmode", [""])[-1].lower()
        secure_modes = {"require", "verify-ca", "verify-full"}
        local_hosts = {"localhost", "127.0.0.1", "::1"}
        if sslmode not in secure_modes:
            if not (allow_insecure_local and parsed.hostname.lower() in local_hosts and sslmode == "disable"):
                raise ValueError("PostgreSQL DSN must explicitly require TLS (sslmode=require or stronger)")

        self._dsn = dsn.strip()
        self.connect_timeout = connect_timeout
        # These attributes satisfy adapter constructor preconditions only.
        # The readiness inventory still rejects this provider without independent evidence.
        self.shared_database = True
        self.production_durable = True

    @classmethod
    def from_environment(cls) -> "PostgresConnectionFactory | None":
        dsn = os.environ.get("CONTROLADOR_POSTGRES_DSN", "").strip()
        if not dsn:
            return None
        if not _enabled("CONTROLADOR_POSTGRES_SHARED_DATABASE_ACK"):
            raise RuntimeError(
                "CONTROLADOR_POSTGRES_SHARED_DATABASE_ACK=true is required when PostgreSQL DSN is configured"
            )
        if not _enabled("CONTROLADOR_POSTGRES_DURABILITY_ACK"):
            raise RuntimeError(
                "CONTROLADOR_POSTGRES_DURABILITY_ACK=true is required when PostgreSQL DSN is configured"
            )
        timeout_value = os.environ.get("CONTROLADOR_POSTGRES_CONNECT_TIMEOUT_SECONDS", "5").strip()
        try:
            timeout = int(timeout_value)
        except ValueError as exc:
            raise RuntimeError("CONTROLADOR_POSTGRES_CONNECT_TIMEOUT_SECONDS must be an integer") from exc
        return cls(
            dsn,
            connect_timeout=timeout,
            shared_database_acknowledged=True,
            durability_acknowledged=True,
            allow_insecure_local=_enabled("CONTROLADOR_POSTGRES_ALLOW_INSECURE_LOCAL"),
        )

    def __call__(self):
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - depends on runtime packaging
            raise RuntimeError("psycopg 3 is required for PostgreSQL runtime storage") from exc
        return psycopg.connect(
            self._dsn,
            connect_timeout=self.connect_timeout,
            application_name="controlador-trade-standalone",
        )

    def __repr__(self) -> str:
        return (
            "PostgresConnectionFactory("
            f"connect_timeout={self.connect_timeout}, "
            "dsn=<redacted>, readiness=UNVERIFIED)"
        )


def build_postgres_runtime_adapters(factory: PostgresConnectionFactory) -> dict[str, Any]:
    """Build and initialize every PostgreSQL adapter currently supported by runtime."""
    from core.postgres_tenant_notification_outbox import PostgresTenantNotificationOutbox
    from integration.postgres_market_timeframe_storage import PostgresMarketTimeframeStorage
    from integration.postgres_tenant_connection_timeframe_storage import PostgresTenantConnectionTimeframeStorage
    from integration.postgres_tenant_mt5_relay_token_storage import PostgresTenantMT5RelayTokenStorage
    from integration.postgres_tenant_oauth_state import PostgresTenantOAuthStateStorage
    from integration.postgres_tenant_oauth_token_storage import PostgresTenantOAuthTokenStorage
    from integration.postgres_tenant_signal_evidence_storage import PostgresTenantSignalEvidenceStorage
    from integration.postgres_tenant_tradingview_alert_storage import PostgresTenantTradingViewAlertStorage
    from integration.postgres_tenant_tradingview_webhook_storage import PostgresTenantTradingViewWebhookStorage
    from security.postgres_tenant_storage import PostgresTenantStorage

    tenant_storage = PostgresTenantStorage(factory)
    adapters: dict[str, Any] = {
        "tenant_state_storage": tenant_storage,
        "tenant_provider_connection_storage": tenant_storage,
        "tenant_decision_memory_storage": tenant_storage,
        "tenant_timeframe_cycle_storage": tenant_storage,
        "tenant_oauth_state_storage": PostgresTenantOAuthStateStorage(factory),
        "tenant_oauth_token_storage": PostgresTenantOAuthTokenStorage(factory),
        "tenant_mt5_relay_token_storage": PostgresTenantMT5RelayTokenStorage(factory),
        "tenant_tradingview_webhook_storage": PostgresTenantTradingViewWebhookStorage(factory),
        "tenant_tradingview_alert_storage": PostgresTenantTradingViewAlertStorage(factory),
        "tenant_signal_evidence_storage": PostgresTenantSignalEvidenceStorage(factory),
        "tenant_connection_timeframe_storage": PostgresTenantConnectionTimeframeStorage(factory),
        "market_timeframe_storage": PostgresMarketTimeframeStorage(factory),
        "tenant_notification_outbox_storage": PostgresTenantNotificationOutbox(factory),
    }

    # Apply the canonical migration chain before the runtime starts any workers.
    tenant_storage.initialize_schema()
    for adapter in adapters.values():
        initialize = getattr(adapter, "initialize_schema", None)
        if callable(initialize):
            initialize()
    return adapters
