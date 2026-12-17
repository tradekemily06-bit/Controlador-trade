"""Persistent, broker-independent startup for the standalone analyst application."""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Mapping

from analysis.decision_store import DecisionStore
from analysis.tenant_signal_evidence_store import TenantSignalEvidenceStore
from analysis.tenant_signal_outcome_store import TenantSignalOutcomeStore
from analysis.tenant_market_snapshot_store import TenantMarketSnapshotStore
from analysis.tenant_timeframe_cycle_store import TenantTimeframeCycleStore
from analysis.tenant_strategy_trial_ledger import TenantStrategyTrialLedger
from analysis.tenant_operation_learning_store import TenantOperationLearningStore
from security.tenant_scoped_learning_state import TenantScopedLearningStateStore
from assistant.chat_service import EcosystemAssistant
from assistant.conversation_store import AssistantConversationStore
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_storage import TenantAtomicListStorage, TenantStorageBoundary
from security.tenant_provider_connections import TenantProviderConnectionRegistry
from integration.tenant_market_data_sessions import TenantMarketDataSessionRegistry
from integration.tenant_connection_timeframe_monitor import TenantConnectionTimeframeMonitor
from integration.deployment_topology_guard import validate_single_replica_sqlite_topology
from integration.multitenant_storage_gate import validate_multi_tenant_storage_gate
from integration.remote_runtime_storage_boundary import validate_remote_legacy_store_boundary
from integration.tenant_provider_connection_service import TenantProviderConnectionService
from integration.tenant_mt5_relay_registry import TenantMT5RelayRegistry
from integration.tenant_mt5_relay_onboarding import TenantMT5RelayTokenVault, TenantMT5RelayOnboardingService
from integration.tenant_tradingview_webhook_vault import TenantTradingViewWebhookVault, TenantTradingViewWebhookOnboardingService
from integration.tenant_tradingview_alert_inbox import TenantTradingViewAlertInbox
from integration.tenant_oauth_state_vault import TenantOAuthStateVault
from integration.tenant_oauth_token_vault import TenantOAuthTokenVault
from integration.tenant_ctrader_oauth_service import TenantCTraderOAuthService
from integration.tenant_oauth_refresh_worker_manager import TenantOAuthRefreshWorkerManager
from integration.tenant_ctrader_account_service import TenantCTraderAccountService
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState
from security.tenant_scoped_decision_memory import TenantScopedDecisionMemory
from integration.tenant_notification_dispatcher import TenantNotificationDispatcher
from core.runtime_process_lock import RuntimeProcessLock
from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue
from finance.fiscal_identity import configured_fiscal_owner_id
from finance.fiscal_pending_queue import FiscalPendingQueue
from finance.fiscal_reserve import FiscalReserve
from finance.tenant_fiscal_store import TenantFiscalStoreFactory
from finance.fiscal_schema import migrate_fiscal_schema
from integration.ecosystem_service import EcosystemService
from integration.standalone_application_factory import build_standalone_application
from integration.standalone_market_analysis import StandaloneMarketAnalysisService
from integration.market_data_provider_registry import MarketDataProviderRegistry
from integration.standalone_market_data_providers import build_configured_market_data_providers
from core.unified_intelligence import UnifiedIntelligence
from core.ecosystem_state_store import EcosystemStateStore
from core.learning_state_store import LearningStateStore
from core.notification_outbox import PersistentNotificationOutbox
from core.sqlite_backup_service import SQLiteBackupService
from core.tenant_fiscal_backup import TenantFiscalBackupService
from core.sqlite_backup_scheduler import SQLiteBackupScheduler
from integration.aws_offsite_backup import (
    EncryptedSQLiteOffsiteBackupReplicator,
    build_aws_offsite_backup_service_from_environment,
)
from core.ecosystem_notifications import EcosystemNotification, NotificationKind, NotificationSeverity
from integration.market_timeframe_monitor import MarketTimeframeMonitor
from integration.notification_outbox_worker import NotificationOutboxWorker
from integration.tenant_notification_outbox_worker import TenantNotificationOutboxWorker
from integration.tenant_notification_owner_outbox_worker import TenantNotificationOwnerOutboxWorker
from integration.tenant_push_receipt_maintenance_worker import TenantPushReceiptMaintenanceWorker
from integration.rss_news_provider import RSSNewsProvider
from integration.news_polling_worker import NewsPollingWorker
from integration.news_source_configuration import build_news_evidence_from_environment
from integration.cached_economic_calendar_context import CachedEconomicCalendarContextProvider
from integration.p139_post_demo_learning import PostDemoLearningBoundary


_REAL_MARKET_DATA_PROVIDER_IDS = frozenset({
    "mt5_relay",
    "mt5_demo",
    "ctrader_open_api",
})


def _resolve_news_assertion_signer(
    signer_factory: Any,
    *,
    expected_issuer: str,
) -> Any:
    """Resolve the host-managed signer; never read signing material from env."""
    if not callable(signer_factory):
        raise RuntimeError(
            "shared PostgreSQL news evidence requires a host-injected "
            "postgres_assertion_signer_factory"
        )
    try:
        signer = signer_factory()
    except Exception as exc:
        raise RuntimeError(
            "shared PostgreSQL news evidence could not resolve its host-managed signer"
        ) from exc
    if (
        not callable(getattr(signer, "issue", None))
        or getattr(signer, "issuer", None) != expected_issuer
        or getattr(signer, "audience", None) != "controlador-postgres-rls"
    ):
        raise RuntimeError(
            "shared PostgreSQL news evidence signer has an invalid issue/issuer/audience contract"
        )
    return signer


def _market_data_provenance_for_provider(provider_id: str | None) -> str | None:
    """Only explicitly verified read-only market-data integrations enter audit."""
    return (
        "REAL_MARKET_DATA"
        if isinstance(provider_id, str) and provider_id.strip() in _REAL_MARKET_DATA_PROVIDER_IDS
        else None
    )


def _select_local_fiscal_repositories(
    runtime_dir: str | Path,
    *,
    shared_storage_required: bool,
) -> tuple[str | None, FiscalReserve | None, FiscalPendingQueue | None, FiscalDomesticPendingQueue | None]:
    """Create legacy fiscal SQLite repositories only for local single-user mode."""
    if type(shared_storage_required) is not bool:
        raise TypeError("shared_storage_required must be a boolean")
    if shared_storage_required:
        # Remote fiscal requests resolve their repositories from the verified
        # TenantContext through TenantFiscalStoreFactory. A process-global
        # fiscal database must never be created as a hidden remote fallback.
        return None, None, None, None

    fiscal_database = Path(runtime_dir) / "fiscal-reserve.sqlite3"
    owner_id = migrate_fiscal_schema(str(fiscal_database))
    return (
        owner_id,
        FiscalReserve(str(fiscal_database)),
        FiscalPendingQueue(str(fiscal_database)),
        FiscalDomesticPendingQueue(str(fiscal_database)),
    )


def _validate_runtime_store_location(store: Any, runtime_dir: Path, filename: str) -> None:
    """Keep SQLite evidence stores inside the directory covered by local backups."""
    if store is None:
        return
    database_path = getattr(store, "database_path", None)
    if database_path is None:
        return  # Non-SQLite shared stores are governed by their deployment adapter.
    expected_entry = runtime_dir / filename
    actual_entry = Path(database_path)
    if expected_entry.is_symlink() or actual_entry.is_symlink():
        raise ValueError(f"{filename} must not be a symlink")
    expected = expected_entry.resolve()
    actual = actual_entry.resolve()
    if actual != expected:
        raise ValueError(
            f"{filename} must be stored inside CONTROLADOR_RUNTIME_DIR for backup coverage"
        )


def _select_tenant_state_storage(default_storage: Any, injected_storage: Any = None) -> Any:
    """Select only a store with the atomic operations required by tenant consumers."""
    selected = default_storage if injected_storage is None else injected_storage
    if selected is None:
        raise TypeError("tenant ecosystem state storage is required; SQLite fallback is forbidden")
    if not isinstance(selected, TenantStorageBoundary):
        raise TypeError("tenant ecosystem state storage must implement TenantStorageBoundary")
    if not isinstance(selected, TenantAtomicListStorage):
        raise TypeError(
            "tenant ecosystem state storage must implement all TenantAtomicListStorage operations"
        )
    return selected


def _select_provider_connection_storage(default_storage: Any, injected_storage: Any = None) -> Any:
    """Select a provider-connection store only when it supports every atomic operation."""
    selected = default_storage if injected_storage is None else injected_storage
    if not isinstance(selected, TenantAtomicListStorage):
        raise TypeError(
            "provider connection storage must implement all TenantAtomicListStorage operations"
        )
    return selected


def _select_tenant_decision_memory_storage(default_storage: Any, injected_storage: Any = None) -> Any:
    """Select a tenant decision store only when indexed inserts remain atomic."""
    selected = default_storage if injected_storage is None else injected_storage
    if not isinstance(selected, TenantStorageBoundary):
        raise TypeError("tenant decision storage must implement TenantStorageBoundary")
    if not callable(getattr(selected, "put_if_absent_with_index", None)):
        raise TypeError("tenant decision storage must implement atomic indexed insert")
    return selected


_GENERIC_POSTGRES_TENANT_STORAGE_KEYS = (
    "tenant_state_storage",
    "tenant_provider_connection_storage",
    "tenant_decision_memory_storage",
    "tenant_timeframe_cycle_storage",
)


def _inject_generic_postgres_tenant_stores(
    kwargs: dict[str, Any],
    storage: TenantStorageBoundary,
    selected: Mapping[str, bool],
) -> tuple[str, ...]:
    """Inject the shared tenant/subject JSONB store only into compatible repositories."""
    injected = []
    for key in _GENERIC_POSTGRES_TENANT_STORAGE_KEYS:
        if selected.get(key) is True:
            kwargs[key] = storage
            injected.append(key)
    return tuple(injected)


# Failed startup workers may be blocked in an external provider/sink. Retain
# their references and the process lock until process exit rather than allowing
# a second runtime to open the same SQLite files concurrently.
_FAILED_STARTUP_LOCKS: list[tuple[Any, tuple[Any, str], ...]] = []
_FAILED_STARTUP_LOCKS_GUARD = threading.Lock()


def _release_failed_startup_lock_when_safe(
    process_lock: Any, workers: tuple[tuple[Any, str], ...]
) -> None:
    # The failed constructor has no runtime object left to call close() again.
    # A small daemon reaper releases the OS lock only after every worker is
    # confirmed stopped; status errors deliberately keep the lock held.
    while True:
        try:
            if all(
                worker.status().get(running_key) is False
                for worker, running_key in workers
            ):
                process_lock.release()
                with _FAILED_STARTUP_LOCKS_GUARD:
                    _FAILED_STARTUP_LOCKS[:] = [
                        item for item in _FAILED_STARTUP_LOCKS
                        if item[0] is not process_lock
                    ]
                return
        except Exception:
            pass
        time.sleep(0.25)


def _stop_workers_and_report_active(workers: tuple[tuple[Any, str], ...]) -> list[str]:
    """Best-effort stop every worker; uncertainty always keeps the process lock held.

    A failure in one provider or notification worker must not prevent the
    remaining workers from receiving their shutdown request. A stop/status
    exception is treated as potentially active, never as proof of termination.
    """
    still_running: list[str] = []
    for worker, running_key in workers:
        if worker is None:
            continue
        name = type(worker).__name__
        try:
            worker.stop()
        except Exception:
            still_running.append(name)
            continue
        try:
            status = worker.status()
        except Exception:
            still_running.append(name)
            continue
        if not isinstance(status, dict) or status.get(running_key) is not False:
            still_running.append(name)
    return still_running


def _cleanup_failed_startup(process_lock: Any, workers: tuple[tuple[Any, str], ...]) -> list[str]:
    try:
        still_running = _stop_workers_and_report_active(workers)
    except Exception:
        # A failed stop/status check is not proof that the worker exited.
        still_running = [
            type(worker).__name__
            for worker, _ in workers
            if worker is not None
        ]
    if still_running:
        # Keep strong references: closing the lock file would release the OS
        # lock while a background worker may still use SQLite.
        retained_workers = tuple(
            (worker, running_key) for worker, running_key in workers if worker is not None
        )
        with _FAILED_STARTUP_LOCKS_GUARD:
            _FAILED_STARTUP_LOCKS.append((process_lock, retained_workers))
        threading.Thread(
            target=_release_failed_startup_lock_when_safe,
            args=(process_lock, retained_workers),
            name="standalone-failed-startup-lock-reaper",
            daemon=True,
        ).start()
    else:
        process_lock.release()
    return still_running


def _validate_backup_scheduler_mode(
    backup_enabled: bool, *, shared_storage_required: bool
) -> None:
    """Never run the legacy SQLite backup scheduler for shared PostgreSQL runtimes."""
    if type(backup_enabled) is not bool or type(shared_storage_required) is not bool:
        raise TypeError("backup scheduler mode flags must be booleans")
    if backup_enabled and shared_storage_required:
        raise RuntimeError(
            "shared-storage runtime cannot use the SQLite backup scheduler; "
            "a PostgreSQL-native backup scheduler must be injected"
        )


def _select_ecosystem_state_store(
    runtime_dir: str | Path, *, shared_storage_required: bool
):
    """Keep the legacy process-global SQLite state store local-only."""
    if type(shared_storage_required) is not bool:
        raise TypeError("shared_storage_required must be a boolean")
    if shared_storage_required:
        return None
    return EcosystemStateStore(Path(runtime_dir) / "ecosystem-state.sqlite3")


def _select_assistant_conversation_store(
    runtime_dir: str | Path,
    storage,
    *,
    shared_storage_required: bool,
):
    """Select tenant-scoped shared history or local-only SQLite, never silently fall back."""
    if type(shared_storage_required) is not bool:
        raise TypeError("shared_storage_required must be a boolean")
    if storage is None:
        if shared_storage_required:
            raise RuntimeError(
                "shared assistant conversation storage is required; SQLite fallback is forbidden"
            )
        return AssistantConversationStore(Path(runtime_dir) / "assistant-conversations.sqlite3")
    if not all(
        callable(getattr(storage, name, None))
        for name in ("initialize_schema", "list", "history", "append", "delete")
    ):
        raise TypeError("assistant conversation storage adapter is incomplete")
    storage.initialize_schema()
    if shared_storage_required and getattr(storage, "ready_for_production", False) is not True:
        raise RuntimeError(
            "shared assistant conversation storage must attest production durability"
        )
    return storage


def _build_legacy_notification_outbox(runtime_dir: str | Path, *, shared_storage_required: bool):
    """Keep the process-global SQLite outbox out of shared-storage runtimes."""
    if type(shared_storage_required) is not bool:
        raise TypeError("shared_storage_required must be a boolean")
    if shared_storage_required:
        return None
    return PersistentNotificationOutbox(Path(runtime_dir) / "notification-outbox.sqlite3")


def _build_tenant_notification_worker(
    *,
    outbox: Any,
    sink: Any,
    owner_provider: Any,
    owner_validator: Any,
    owner_outbox_factory: Any,
    remote_required: bool,
    external: bool,
):
    """Select the owner-bound worker for remote delivery, preserving local simulation.

    Remote delivery must never fall back to the legacy single-outbox worker.
    A dedicated external process can call run_forever() on the returned worker.
    """
    owner_dependencies = (owner_provider, owner_validator, owner_outbox_factory)
    configured = tuple(value is not None for value in owner_dependencies)
    if any(configured) and not all(configured):
        raise ValueError(
            "owner-scoped notification worker requires owner provider, validator and outbox factory"
        )
    if sink is None:
        if any(configured):
            raise ValueError("owner-scoped notification worker requires a delivery sink")
        return None
    if all(configured):
        worker = TenantNotificationOwnerOutboxWorker(
            owner_provider,
            owner_validator,
            owner_outbox_factory,
            sink,
        )
    else:
        if remote_required:
            raise RuntimeError(
                "remote notification delivery requires owner-scoped provider, validator and bound outbox factory"
            )
        if outbox is None:
            raise ValueError("local notification delivery requires an outbox")
        worker = TenantNotificationOutboxWorker(outbox, sink)
    if remote_required and not external:
        raise RuntimeError(
            "remote notification worker must run as a separately supervised process"
        )
    if not external:
        worker.start()
    return worker


def _validate_push_delivery_gate(
    *,
    required: bool,
    notification_sink: Any,
    owner_provider: Any,
    owner_validator: Any,
    owner_outbox_factory: Any,
    subscription_registry: Any,
    public_key_provider: Any,
    receipt_service: Any,
    receipt_context_provider: Any,
    receipt_context_validator: Any,
    allowed_origin: str | None,
) -> None:
    if not required:
        return
    required_callables = {
        "tenant_notification_owner_provider": owner_provider,
        "tenant_notification_owner_validator": owner_validator,
        "tenant_notification_owner_outbox_factory": owner_outbox_factory,
        "tenant_push_public_key_provider": public_key_provider,
        "tenant_push_receipt_context_provider": receipt_context_provider,
        "tenant_push_receipt_context_validator": receipt_context_validator,
    }
    missing = [name for name, value in required_callables.items() if not callable(value)]
    if notification_sink is None or not (
        callable(notification_sink) or callable(getattr(notification_sink, "send", None))
    ):
        missing.append("tenant_notification_sink")
    if subscription_registry is None or getattr(
        subscription_registry, "production_durable", False
    ) is not True:
        missing.append("production-durable tenant_push_subscription_registry")
    readiness = getattr(receipt_service, "verify_readiness", None)
    if not callable(readiness):
        missing.append("tenant_push_receipt_service.verify_readiness")
    else:
        try:
            proof = readiness()
        except Exception:
            proof = None
        if not isinstance(proof, Mapping) or (
            proof.get("backend_durable") is not True
            or proof.get("encryption_key_available") is not True
        ):
            missing.append("secret-managed durable device receipt storage")
    parsed = urlsplit(allowed_origin or "")
    if (
        parsed.scheme != "https" or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
    ):
        missing.append("HTTPS tenant_push_allowed_origin")
    if missing:
        raise RuntimeError(
            "device push delivery blocked: missing or unverified dependencies: "
            + ", ".join(missing)
        )


class StandaloneRuntime:
    """Owns one durable single-user runtime and its process-exclusive lock.

    This runtime intentionally does not instantiate MT5, a broker executor or
    the legacy operational runtime. Market-data adapters must be injected and
    validated separately before the Analysis area can produce a market reading.
    """

    def __init__(
        self,
        runtime_dir: str | Path | None = None,
        *,
        market_data_provider=None,
        market_data_source: str | None = None,
        market_data_providers: Mapping[str, tuple[Any, str]] | None = None,
        selected_market_data_provider: str | None = None,
        notification_sink=None,
        tenant_notification_sink=None,
        tenant_notification_owner_provider=None,
        tenant_notification_owner_validator=None,
        tenant_notification_owner_outbox_factory=None,
        tenant_push_subscription_registry=None,
        tenant_push_public_key_provider=None,
        tenant_push_receipt_service=None,
        tenant_push_receipt_context_provider=None,
        tenant_push_receipt_context_validator=None,
        tenant_push_allowed_origin: str | None = None,
        provider_secret_resolver=None,
        provider_adapter_factories: Mapping[str, Any] | None = None,
        ctrader_oauth_cipher=None,
        ctrader_oauth_http_client=None,
        ctrader_oauth_exchange_code=None,
        ctrader_oauth_refresh_tokens=None,
        ctrader_oauth_client_id: str | None = None,
        ctrader_oauth_redirect_uri: str | None = None,
        ctrader_refresh_lease_provider=None,
        ctrader_transport_factory=None,
        economic_calendar_worker=None,
        economic_calendar_store=None,
        news_evidence_correlator=None,
        news_evidence_storage=None,
        news_evidence_context: TenantContext | None = None,
        assistant_conversation_storage=None,
        tenant_market_snapshot_storage=None,
        tenant_strategy_trial_storage=None,
        tenant_operation_learning_storage=None,
        tenant_state_storage=None,
        tenant_notification_outbox=None,
        tenant_provider_connection_storage=None,
        tenant_decision_memory_storage=None,
        tenant_oauth_state_storage=None,
        tenant_oauth_token_storage=None,
        tenant_mt5_relay_token_storage=None,
        tenant_tradingview_webhook_storage=None,
        tenant_tradingview_alert_storage=None,
        tenant_signal_evidence_storage=None,
        tenant_connection_timeframe_storage=None,
        market_timeframe_storage=None,
        tenant_timeframe_cycle_storage=None,
        tenant_fiscal_storage=None,
        tenant_membership_resolver=None,
        postgres_assertion_signer_factory=None,
    ) -> None:
        if postgres_assertion_signer_factory is not None and not callable(postgres_assertion_signer_factory):
            raise TypeError("postgres_assertion_signer_factory must be a trusted callable")
        # This check runs before runtime directories, locks, SQLite files or
        # workers are created, and also covers direct constructor callers.
        economic_calendar_adapter = (
            economic_calendar_store
            if economic_calendar_store is not None
            else getattr(getattr(economic_calendar_worker, "service", None), "store", None)
        )
        remote_access_required = (
            os.getenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower()
            in {"1", "true", "yes"}
        )
        remote_persistence_required = (
            os.getenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", "").strip().lower()
            in {"1", "true", "yes"}
            or remote_access_required
        )
        # The tenant adapters below do not yet replace the runtime's legacy
        # global fiscal/state/decision/notification stores. Reject remote
        # startup before creating directories, locks, SQLite files or workers.
        validate_remote_legacy_store_boundary(
            required=remote_persistence_required,
            disabled_stores=(
                (
                    "legacy_global_learning_state",
                    "legacy_decision_history",
                    "legacy_notification_outbox",
                )
                if remote_access_required else ()
            ),
        )
        validate_multi_tenant_storage_gate(
            required=(
                os.getenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", "").strip().lower()
                in {"1", "true", "yes"}
                or os.getenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower()
                in {"1", "true", "yes"}
            ),
            configured_adapters={
                "tenant_fiscal_storage": tenant_fiscal_storage,
                "assistant_conversation_storage": assistant_conversation_storage,
                "tenant_market_snapshot_storage": tenant_market_snapshot_storage,
                "tenant_strategy_trial_storage": tenant_strategy_trial_storage,
                "tenant_operation_learning_storage": tenant_operation_learning_storage,
                "tenant_connection_timeframe_storage": tenant_connection_timeframe_storage,
                "market_timeframe_storage": market_timeframe_storage,
                "economic_calendar_store": economic_calendar_adapter,
                "tenant_state_storage": tenant_state_storage,
                "tenant_provider_connection_storage": tenant_provider_connection_storage,
                "tenant_decision_memory_storage": tenant_decision_memory_storage,
                "tenant_timeframe_cycle_storage": tenant_timeframe_cycle_storage,
                "news_evidence_storage": news_evidence_storage,
                "tenant_notification_outbox": tenant_notification_outbox,
                "tenant_oauth_state_storage": tenant_oauth_state_storage,
                "tenant_oauth_token_storage": tenant_oauth_token_storage,
                "tenant_mt5_relay_token_storage": tenant_mt5_relay_token_storage,
                "tenant_tradingview_webhook_storage": tenant_tradingview_webhook_storage,
                "tenant_tradingview_alert_storage": tenant_tradingview_alert_storage,
                "tenant_signal_evidence_storage": tenant_signal_evidence_storage,
                "tenant_membership_resolver": tenant_membership_resolver,
            },
        )

        _validate_push_delivery_gate(
            required=(
                os.getenv("CONTROLADOR_PUSH_DELIVERY_REQUIRED", "").strip().lower()
                in {"1", "true", "yes"}
                or os.getenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower()
                in {"1", "true", "yes"}
            ),
            notification_sink=tenant_notification_sink,
            owner_provider=tenant_notification_owner_provider,
            owner_validator=tenant_notification_owner_validator,
            owner_outbox_factory=tenant_notification_owner_outbox_factory,
            subscription_registry=tenant_push_subscription_registry,
            public_key_provider=tenant_push_public_key_provider,
            receipt_service=tenant_push_receipt_service,
            receipt_context_provider=tenant_push_receipt_context_provider,
            receipt_context_validator=tenant_push_receipt_context_validator,
            allowed_origin=tenant_push_allowed_origin,
        )

        configured_identity = os.getenv("CONTROLADOR_SINGLE_USER_IDENTITY", "").strip()
        if not configured_identity:
            raise RuntimeError("CONTROLADOR_SINGLE_USER_IDENTITY precisa estar configurada")

        # The current runtime uses local SQLite and process-local adapters.
        # Fail closed when the deployment declares multiple replicas; readiness
        # must not rely on operators remembering an undocumented topology limit.
        # Shared-persistence mode is also incompatible with this SQLite
        # runtime, even when remote HTTP access has not been enabled yet.
        # Do not let the multi-tenant gate pass and then create global SQLite
        # repositories (fiscal reserve, legacy state, leases or worker stores).
        self.deployment_topology = validate_single_replica_sqlite_topology(
            remote_access_required=remote_persistence_required
        )

        self.runtime_dir = Path(
            runtime_dir or os.getenv("CONTROLADOR_RUNTIME_DIR", ".runtime-standalone")
        ).resolve()
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.process_lock = RuntimeProcessLock(self.runtime_dir / "standalone-app.lock")
        self.process_lock.acquire()
        self.closed = False
        # Host-owned factory keeps PostgreSQL RLS signing material outside the runtime.
        # It may return a rotating signer backed by the deployment secret manager.
        self.postgres_assertion_signer_factory = postgres_assertion_signer_factory
        self.tenant_push_subscription_registry = tenant_push_subscription_registry
        if tenant_push_receipt_service is not None and not callable(
            getattr(tenant_push_receipt_service, "acknowledge", None)
        ):
            self.process_lock.release()
            raise TypeError("tenant_push_receipt_service must implement acknowledge")
        self.tenant_push_receipt_service = tenant_push_receipt_service
        if tenant_push_receipt_context_provider is not None and not callable(tenant_push_receipt_context_provider):
            self.process_lock.release()
            raise TypeError("tenant_push_receipt_context_provider must be callable")
        if tenant_push_receipt_context_validator is not None and not callable(tenant_push_receipt_context_validator):
            self.process_lock.release()
            raise TypeError("tenant_push_receipt_context_validator must be a trusted callable")
        if (tenant_push_receipt_context_provider is None) != (tenant_push_receipt_context_validator is None):
            self.process_lock.release()
            raise ValueError("receipt maintenance requires both owner provider and trusted validator")
        if tenant_push_receipt_context_provider is not None and tenant_push_receipt_service is None:
            self.process_lock.release()
            raise ValueError("receipt maintenance requires tenant_push_receipt_service")
        self.tenant_push_receipt_maintenance_worker = None
        self.tenant_push_allowed_origin = (
            tenant_push_allowed_origin
            or os.getenv("CONTROLADOR_PUSH_RECEIPT_ALLOWED_ORIGIN", "").strip()
            or None
        )
        # Explicitly track injected persistence adapters. Presence is not proof
        # of durability, health, tenant isolation, or backup/restore coverage.
        self.injected_storage_adapters = {
            name: adapter for name, adapter in {
                "tenant_state": tenant_state_storage,
                "tenant_notification_outbox": tenant_notification_outbox,
                "news_evidence": news_evidence_storage,
                "assistant_conversations": assistant_conversation_storage,
                "market_snapshots": tenant_market_snapshot_storage,
                "strategy_trials": tenant_strategy_trial_storage,
                "operation_learning": tenant_operation_learning_storage,
                "provider_connections": tenant_provider_connection_storage,
                "decision_memory": tenant_decision_memory_storage,
                "oauth_state": tenant_oauth_state_storage,
                "oauth_tokens": tenant_oauth_token_storage,
                "mt5_relay_tokens": tenant_mt5_relay_token_storage,
                "tradingview_webhook_secrets": tenant_tradingview_webhook_storage,
                "tradingview_alerts": tenant_tradingview_alert_storage,
                "signal_evidence": tenant_signal_evidence_storage,
                "tenant_market_data": tenant_connection_timeframe_storage,
                "market_timeframe": market_timeframe_storage,
                "timeframe_cycles": tenant_timeframe_cycle_storage,
                "tenant_fiscal": tenant_fiscal_storage,
                "tenant_membership": tenant_membership_resolver,
            }.items() if adapter is not None
        }
        if tenant_push_public_key_provider is not None and not callable(tenant_push_public_key_provider):
            self.process_lock.release()
            raise TypeError("tenant_push_public_key_provider must be callable")
        self.tenant_push_public_key_provider = tenant_push_public_key_provider
        self.economic_calendar_worker = economic_calendar_worker
        self.news_polling_worker = None
        if economic_calendar_worker is not None and not all(
            callable(getattr(economic_calendar_worker, name, None))
            for name in ("start", "stop", "status")
        ):
            self.process_lock.release()
            raise TypeError("economic_calendar_worker must implement start, stop and status")
        self.economic_calendar_store = (
            economic_calendar_store
            if economic_calendar_store is not None
            else getattr(getattr(economic_calendar_worker, "service", None), "store", None)
        )
        try:
            if self.economic_calendar_store is not None:
                initialize_calendar_schema = getattr(self.economic_calendar_store, "initialize_schema", None)
                if not callable(initialize_calendar_schema):
                    raise TypeError("economic calendar store must implement initialize_schema")
                initialize_calendar_schema()
                if getattr(self.economic_calendar_store, "storage", None) is not None:
                    self.injected_storage_adapters["economic_calendar"] = self.economic_calendar_store.storage
            _validate_runtime_store_location(
                self.economic_calendar_store, self.runtime_dir, "economic-calendar.sqlite3"
            )
            # The process lock must be held before local migrations or
            # repositories touch the SQLite runtime. Remote fiscal requests
            # resolve only through the verified tenant-scoped shared adapter.
            (
                self.fiscal_owner_id,
                self.fiscal_reserve,
                self.foreign_pending,
                self.domestic_pending,
            ) = _select_local_fiscal_repositories(
                self.runtime_dir,
                shared_storage_required=remote_persistence_required,
            )

            ecosystem_state_store = _select_ecosystem_state_store(
                self.runtime_dir,
                shared_storage_required=remote_persistence_required,
            )
            tenant_storage = (
                None
                if remote_persistence_required
                else SQLiteTenantStorage(self.runtime_dir / "tenant-state.sqlite3")
            )
            # This storage backs tenant preferences/notifications and the
            # request-scoped Study adapter. Remote mode routes Study state,
            # decision history and notifications through tenant-scoped stores;
            # legacy global documents are not loaded or written.
            # Other local repositories remain subject to the remote storage gate.
            selected_tenant_state_storage = _select_tenant_state_storage(
                tenant_storage, tenant_state_storage
            )
            self.tenant_state = TenantScopedEcosystemState(selected_tenant_state_storage)
            # Study reads use the same tenant/subject storage boundary as other
            # repositories; request handlers must still supply verified context.
            self.tenant_learning_state_store = TenantScopedLearningStateStore(
                selected_tenant_state_storage
            )
            cycle_storage = (
                tenant_timeframe_cycle_storage
                if remote_persistence_required
                else (tenant_timeframe_cycle_storage or tenant_storage)
            )
            if cycle_storage is None:
                raise TypeError(
                    "tenant timeframe-cycle storage is required; SQLite fallback is forbidden"
                )
            self.timeframe_cycle_store = TenantTimeframeCycleStore(cycle_storage)
            selected_provider_connection_storage = _select_provider_connection_storage(
                tenant_storage, tenant_provider_connection_storage
            )
            self.tenant_provider_connections = TenantProviderConnectionRegistry(
                selected_provider_connection_storage
            )
            if ctrader_oauth_http_client is not None:
                if ctrader_oauth_exchange_code is not None or ctrader_oauth_refresh_tokens is not None:
                    raise RuntimeError("use ctrader_oauth_http_client ou callbacks separados, não ambos")
                ctrader_oauth_exchange_code = getattr(ctrader_oauth_http_client, "exchange_code", None)
                ctrader_oauth_refresh_tokens = getattr(ctrader_oauth_http_client, "refresh_tokens", None)
                if ctrader_transport_factory is None:
                    ctrader_transport_factory = getattr(
                        ctrader_oauth_http_client, "create_readonly_transport", None
                    )
            ctrader_oauth_configured = any((
                ctrader_oauth_cipher is not None,
                ctrader_oauth_http_client is not None,
                ctrader_oauth_exchange_code is not None,
                ctrader_oauth_refresh_tokens is not None,
                ctrader_oauth_client_id is not None,
                ctrader_oauth_redirect_uri is not None,
            ))
            self.tenant_ctrader_oauth_service = None
            self.tenant_ctrader_account_service = None
            self.tenant_ctrader_token_vault = None
            self.tenant_oauth_refresh_worker = None
            ctrader_token_vault = None
            if ctrader_oauth_configured:
                if any(value is None for value in (
                    ctrader_oauth_cipher, ctrader_oauth_exchange_code,
                    ctrader_oauth_refresh_tokens, ctrader_oauth_client_id,
                    ctrader_oauth_redirect_uri,
                )):
                    raise RuntimeError(
                        "cTrader OAuth exige cipher KMS, cliente de troca, client_id e redirect_uri"
                    )
                ctrader_state_vault = TenantOAuthStateVault(
                    None if tenant_oauth_state_storage is not None
                    else self.runtime_dir / "tenant-ctrader-oauth-state.sqlite3",
                    self.tenant_provider_connections,
                    storage=tenant_oauth_state_storage,
                )
                ctrader_token_vault = TenantOAuthTokenVault(
                    None if tenant_oauth_token_storage is not None
                    else self.runtime_dir / "tenant-ctrader-oauth-tokens.sqlite3",
                    self.tenant_provider_connections,
                    ctrader_oauth_cipher,
                    storage=tenant_oauth_token_storage,
                )
                self.tenant_ctrader_token_vault = ctrader_token_vault
                self.tenant_ctrader_oauth_service = TenantCTraderOAuthService(
                    self.tenant_provider_connections,
                    ctrader_state_vault,
                    ctrader_token_vault,
                    client_id=ctrader_oauth_client_id,
                    redirect_uri=ctrader_oauth_redirect_uri,
                    exchange_code=ctrader_oauth_exchange_code,
                    refresh_tokens=ctrader_oauth_refresh_tokens,
                    refresh_lease_provider=ctrader_refresh_lease_provider,
                    on_tokens_stored=lambda owner: self.tenant_oauth_refresh_worker.register_owner(owner),
                )
            if self.tenant_ctrader_oauth_service is not None:
                self.tenant_oauth_refresh_worker = TenantOAuthRefreshWorkerManager(
                    self.tenant_ctrader_token_vault,
                    self.tenant_ctrader_oauth_service,
                    max_owners=100,
                    poll_interval_seconds=60,
                    refresh_within_seconds=900,
                )
            self.tenant_market_data_sessions = TenantMarketDataSessionRegistry(
                self.tenant_provider_connections
            )
            if ctrader_transport_factory is not None:
                if not callable(ctrader_transport_factory) or ctrader_token_vault is None:
                    raise RuntimeError("cTrader account selection requires OAuth token vault and trusted transport factory")
                self.tenant_ctrader_account_service = TenantCTraderAccountService(
                    self.tenant_provider_connections,
                    self.tenant_market_data_sessions,
                    ctrader_token_vault,
                    transport_factory=ctrader_transport_factory,
                    oauth_service=self.tenant_ctrader_oauth_service,
                )
            self.tenant_mt5_relay_token_vault = TenantMT5RelayTokenVault(
                None if tenant_mt5_relay_token_storage is not None
                else self.runtime_dir / "tenant-mt5-relay-tokens.sqlite3",
                self.tenant_provider_connections,
                storage=tenant_mt5_relay_token_storage,
            )
            self.tenant_mt5_relay_token_resolver = self.tenant_mt5_relay_token_vault
            self.tenant_mt5_relay_registry = TenantMT5RelayRegistry(
                self.tenant_provider_connections,
                self.runtime_dir / "tenant-mt5-relays",
                self.tenant_mt5_relay_token_vault.source_id,
                sessions=self.tenant_market_data_sessions,
            )
            self.tenant_mt5_relay_onboarding = TenantMT5RelayOnboardingService(
                self.tenant_provider_connections, self.tenant_mt5_relay_token_vault
            )
            self.tenant_tradingview_webhook_vault = TenantTradingViewWebhookVault(
                None if tenant_tradingview_webhook_storage is not None
                else self.runtime_dir / "tenant-tradingview-webhook-secrets.sqlite3",
                self.tenant_provider_connections,
                storage=tenant_tradingview_webhook_storage,
            )
            self.tenant_tradingview_webhook_onboarding = TenantTradingViewWebhookOnboardingService(
                self.tenant_provider_connections, self.tenant_tradingview_webhook_vault
            )
            def publish_tradingview_alert(context, event):
                notification = EcosystemNotification(
                    notification_id=f"tradingview:{event['connection_id']}:{event['event_id']}",
                    kind=NotificationKind.MARKET,
                    severity=NotificationSeverity.IMPORTANT,
                    title=f"Alerta TradingView: {event['ticker']} — {event['action']}",
                    message=(
                        f"TradingView enviou um alerta {event['action']} para {event['ticker']} "
                        f"no intervalo {event['interval']}. Evento recebido e armazenado; "
                        "nenhuma ordem foi enviada."
                    ),
                    requires_attention=True,
                )
                self.ecosystem_service.publish_tenant_notification(context, notification)

            self.tenant_tradingview_alert_inbox = TenantTradingViewAlertInbox(
                None if tenant_tradingview_alert_storage is not None
                else self.runtime_dir / "tenant-tradingview-alerts.sqlite3",
                self.tenant_provider_connections,
                self.tenant_tradingview_webhook_vault,
                on_event=publish_tradingview_alert,
                storage=tenant_tradingview_alert_storage,
            )
            self.tenant_provider_connection_service = TenantProviderConnectionService(
                self.tenant_provider_connections,
                self.tenant_market_data_sessions,
                secret_resolver=provider_secret_resolver,
                adapter_factories=provider_adapter_factories,
            )
            selected_decision_memory_storage = _select_tenant_decision_memory_storage(
                tenant_storage, tenant_decision_memory_storage
            )
            self.tenant_decision_memory = TenantScopedDecisionMemory(
                selected_decision_memory_storage
            )
            self.local_tenant_context = TenantContext(
                tenant_id="local-single-user",
                subject_id=configured_identity,
            )
            self.signal_evidence_store = TenantSignalEvidenceStore(
                None if tenant_signal_evidence_storage is not None
                else self.runtime_dir / "tenant-signal-evidence.sqlite3",
                storage=tenant_signal_evidence_storage,
            )
            self.signal_outcome_store = TenantSignalOutcomeStore(
                self.signal_evidence_store
            )
            # Share the already allowlisted and backed-up signal-evidence database.
            self.strategy_trial_ledger = (
                TenantStrategyTrialLedger(self.runtime_dir / "tenant-signal-evidence.sqlite3")
                if tenant_strategy_trial_storage is None
                else TenantStrategyTrialLedger(storage=tenant_strategy_trial_storage)
            )
            # Post-operation notes are durably retained per tenant/subject.
            # Caller-matched outcomes remain investigation-only and cannot train.
            self.operation_learning_store = (
                TenantOperationLearningStore(self.runtime_dir / "tenant-signal-evidence.sqlite3")
                if tenant_operation_learning_storage is None
                else TenantOperationLearningStore(storage=tenant_operation_learning_storage)
            )
            self.post_demo_learning_boundary = PostDemoLearningBoundary(
                store=self.operation_learning_store
            )
            self.market_snapshot_store = (
                TenantMarketSnapshotStore(self.runtime_dir / "tenant-signal-evidence.sqlite3")
                if tenant_market_snapshot_storage is None
                else TenantMarketSnapshotStore(storage=tenant_market_snapshot_storage)
            )
            _validate_runtime_store_location(
                self.market_snapshot_store, self.runtime_dir, "tenant-signal-evidence.sqlite3"
            )
            def persist_market_snapshot(snapshot, owner, snapshot_id, source_id):
                return self.market_snapshot_store.record(
                    owner, snapshot_id=snapshot_id, source_id=source_id, snapshot=snapshot
                )
            # Rebuild configured generic provider sessions only after a fresh
            # tenant-scoped vault resolution and provider handshake.
            self.provider_recovery_status = self.tenant_provider_connection_service.reconnect_available(
                self.local_tenant_context
            )
            self.ctrader_recovery_status = []
            if self.tenant_oauth_refresh_worker is not None:
                for refresh_owner in self.tenant_ctrader_token_vault.list_refresh_owners(limit=100):
                    self.tenant_oauth_refresh_worker.register_owner(refresh_owner)
            if self.tenant_ctrader_account_service is not None:
                self.ctrader_recovery_status = (
                    self.tenant_ctrader_account_service.reconnect_available(
                        self.local_tenant_context
                    )
                )
            # Prepared owner-sharded fiscal repositories are available as an
            # internal primitive; remote HTTP requests remain fail-closed until
            # trusted identity, durable storage and recovery are production-ready.
            self.tenant_fiscal_store_factory = TenantFiscalStoreFactory(
                self.runtime_dir,
                storage=tenant_fiscal_storage,
                require_shared_storage=remote_persistence_required,
            )
            if tenant_membership_resolver is not None:
                if not callable(getattr(tenant_membership_resolver, "is_active", None)):
                    raise TypeError("tenant membership resolver must implement is_active")
                initialize_memberships = getattr(tenant_membership_resolver, "initialize_schema", None)
                if callable(initialize_memberships):
                    initialize_memberships()
            self.tenant_membership_resolver = tenant_membership_resolver
            membership_connection_factory = getattr(
                tenant_membership_resolver, "connection_factory", None
            )
            if membership_connection_factory is None:
                membership_connection_factory = next(
                    (
                        getattr(adapter, "connection_factory", None)
                        for adapter in self.injected_storage_adapters.values()
                        if getattr(adapter, "connection_factory", None) is not None
                    ),
                    None,
                )
            self.postgres_connection_factory = membership_connection_factory
            if membership_connection_factory is not None:
                self.injected_storage_adapters["postgres_connection"] = membership_connection_factory
            # Available to trusted, explicitly addressed event producers.
            # No global broadcast or automatic legacy-event migration occurs.
            self.tenant_notification_dispatcher = TenantNotificationDispatcher(
                self.tenant_state,
                outbox=tenant_notification_outbox,
            )
            self.notification_outbox = _build_legacy_notification_outbox(
                self.runtime_dir,
                shared_storage_required=remote_persistence_required,
            )
            self.tenant_notification_worker_external = (
                os.getenv("CONTROLADOR_TENANT_NOTIFICATION_WORKER_EXTERNAL", "")
                .strip().lower() in {"1", "true", "yes"}
            )
            remote_notification_runtime = os.getenv(
                "CONTROLADOR_REMOTE_ACCESS_REQUIRED", ""
            ).strip().lower() in {"1", "true", "yes"}
            self.tenant_notification_worker = _build_tenant_notification_worker(
                outbox=self.tenant_notification_dispatcher.outbox,
                sink=tenant_notification_sink,
                owner_provider=tenant_notification_owner_provider,
                owner_validator=tenant_notification_owner_validator,
                owner_outbox_factory=tenant_notification_owner_outbox_factory,
                remote_required=remote_notification_runtime,
                external=self.tenant_notification_worker_external,
            )
            self.tenant_push_receipt_maintenance_worker_external = (
                os.getenv("CONTROLADOR_TENANT_PUSH_RECEIPT_MAINTENANCE_EXTERNAL", "")
                .strip().lower() in {"1", "true", "yes"}
            )
            self.tenant_push_receipt_maintenance_worker = None
            if tenant_push_receipt_service is not None and tenant_push_receipt_context_provider is not None:
                self.tenant_push_receipt_maintenance_worker = TenantPushReceiptMaintenanceWorker(
                    tenant_push_receipt_service,
                    tenant_push_receipt_context_provider,
                    tenant_push_receipt_context_validator,
                )
                if not self.tenant_push_receipt_maintenance_worker_external:
                    self.tenant_push_receipt_maintenance_worker.start()
            # The legacy global outbox is retained read-only for historical
            # inspection/backup. New events use the tenant dispatcher above;
            # never start a second delivery worker that could replay duplicates.
            self.notification_worker = None
            self.legacy_notification_worker_status = (
                "DISABLED_TENANT_OUTBOX_IS_CANONICAL"
                if notification_sink is not None
                else "NOT_CONFIGURED"
            )
            self.backup_scheduler = None
            backup_enabled = os.getenv(
                "CONTROLADOR_AUTOMATIC_BACKUP_ENABLED", ""
            ).strip().lower() in {"1", "true", "yes"}
            offsite_backup_enabled = os.getenv(
                "CONTROLADOR_OFFSITE_BACKUP_ENABLED", ""
            ).strip().lower() in {"1", "true", "yes"}
            _validate_backup_scheduler_mode(
                backup_enabled, shared_storage_required=remote_persistence_required
            )
            if offsite_backup_enabled and not backup_enabled:
                raise RuntimeError(
                    "offsite backup requires CONTROLADOR_AUTOMATIC_BACKUP_ENABLED=1"
                )
            if backup_enabled:
                backup_dir_value = os.getenv("CONTROLADOR_BACKUP_DIR", "").strip()
                if not backup_dir_value:
                    raise RuntimeError(
                        "CONTROLADOR_BACKUP_DIR é obrigatório quando backups automáticos estão habilitados"
                    )
                interval_value = os.getenv(
                    "CONTROLADOR_BACKUP_INTERVAL_SECONDS", "86400"
                ).strip()
                try:
                    backup_interval = int(interval_value)
                except ValueError as exc:
                    raise RuntimeError(
                        "CONTROLADOR_BACKUP_INTERVAL_SECONDS deve ser um inteiro"
                    ) from exc
                backup_service = SQLiteBackupService(
                    self.runtime_dir, backup_dir_value
                )
                tenant_fiscal_backup_service = TenantFiscalBackupService(
                    self.tenant_fiscal_store_factory,
                    backup_dir_value,
                    shared_postgres_connection_factory=self.postgres_connection_factory,
                )
                offsite_backup_service = None
                if offsite_backup_enabled:
                    aws_backup_service = build_aws_offsite_backup_service_from_environment()
                    restore_drill_enabled = os.getenv(
                        "CONTROLADOR_BACKUP_RESTORE_DRILL_ENABLED", ""
                    ).strip().lower() in {"1", "true", "yes"}
                    offsite_backup_service = EncryptedSQLiteOffsiteBackupReplicator(
                        aws_backup_service,
                        backup_directories={
                            "runtime_databases": Path(backup_dir_value),
                            "additional_1": Path(backup_dir_value),
                        },
                        restore_drill_enabled=restore_drill_enabled,
                    )
                    self.injected_storage_adapters["offsite_backup"] = offsite_backup_service
                self.backup_scheduler = SQLiteBackupScheduler(
                    backup_service,
                    additional_backup_services=(tenant_fiscal_backup_service,),
                    offsite_backup_service=offsite_backup_service,
                    interval_seconds=backup_interval,
                )
                self.backup_scheduler.start()
            self.news_evidence_context = news_evidence_context or self.local_tenant_context
            self.news_evidence_shared = news_evidence_storage is not None and news_evidence_context is not None
            if self.news_evidence_shared and (
                self.news_evidence_context.tenant_id == "local-single-user"
                or self.news_evidence_context.subject_id == self.local_tenant_context.subject_id
            ):
                raise PermissionError(
                    "shared public news evidence requires a dedicated system identity, not the local user"
                )
            if news_evidence_correlator is None:
                news_evidence_correlator = build_news_evidence_from_environment(
                    runtime_dir=self.runtime_dir,
                    tenant_id=self.news_evidence_context.tenant_id,
                    subject_id=self.news_evidence_context.subject_id,
                    store_adapter=news_evidence_storage,
                )
            if news_evidence_correlator is not None:
                evidence_store = getattr(news_evidence_correlator, "store", None)
                if evidence_store is not None and (
                    getattr(evidence_store, "tenant_id", None) != self.news_evidence_context.tenant_id
                    or getattr(evidence_store, "subject_id", None) != self.news_evidence_context.subject_id
                ):
                    raise PermissionError(
                        "news evidence store must match its explicitly configured service identity"
                    )
                _validate_runtime_store_location(
                    evidence_store, self.runtime_dir, "news-evidence.sqlite3"
                )
            self.ecosystem_service = EcosystemService(
                # Remote mode must not even load global decision or Study history.
                decision_store=(
                    None if remote_notification_runtime
                    else DecisionStore(str(self.runtime_dir / "decision-memory.sqlite3"))
                ),
                learning_state_store=(
                    None if remote_notification_runtime
                    else LearningStateStore(ecosystem_state_store)
                ),
                legacy_learning_disabled=remote_notification_runtime,
                legacy_decision_history_disabled=remote_notification_runtime,
                # The tenant dispatcher owns remote notification reads/writes;
                # never hydrate or enqueue the legacy process-global inbox.
                notification_state_store=(
                    None if remote_notification_runtime else ecosystem_state_store
                ),
                notification_outbox=(
                    None if remote_notification_runtime else self.notification_outbox
                ),
                legacy_notifications_disabled=remote_notification_runtime,
                news_provider=RSSNewsProvider.from_environment(),
                news_evidence_correlator=news_evidence_correlator,
                tenant_decision_memory=self.tenant_decision_memory,
                default_tenant_context=self.local_tenant_context,
                tenant_notification_dispatcher=self.tenant_notification_dispatcher,
            )
            self.news_provider = self.ecosystem_service.news
            calendar_context_provider = CachedEconomicCalendarContextProvider(
                self.economic_calendar_store, self.economic_calendar_worker
            )
            def read_cached_news_context(symbol: str) -> dict[str, Any]:
                # Never trigger ad-hoc network reads from a market-analysis
                # cycle. The managed worker owns collection; analysis consumes
                # only its cached, owner-scoped evidence snapshot.
                if not self.ecosystem_service.news_polling_managed:
                    return {
                        "live": False,
                        "evidence_processing": {"status": "WORKER_NOT_CONFIGURED", "records": []},
                    }
                return self.ecosystem_service.news_status(limit=50, symbol=symbol)

            self.intelligence = UnifiedIntelligence(
                senior_context=self.ecosystem_service.senior_context
            )
            provider_map = dict(market_data_providers or {})
            configured_provider_list = (
                os.getenv("CONTROLADOR_MARKET_DATA_PROVIDERS", "").strip()
                or os.getenv("CONTROLADOR_MARKET_DATA_PROVIDER", "").strip()
                or ""
            )
            configured_provider = (
                selected_market_data_provider
                or os.getenv("CONTROLADOR_SELECTED_MARKET_DATA_PROVIDER", "").strip()
                or os.getenv("CONTROLADOR_MARKET_DATA_PROVIDER", "").strip()
                or None
            )
            if configured_provider == "icmarkets_mt5_demo":
                configured_provider = "mt5_demo"
            if not provider_map and market_data_provider is None:
                provider_map = build_configured_market_data_providers(
                    configured_provider_list or configured_provider
                )
            if configured_provider is None and provider_map:
                configured_provider = next(iter(provider_map))
            if market_data_provider is not None:
                if provider_map:
                    raise ValueError("use market_data_provider or market_data_providers, not both")
                if not isinstance(market_data_source, str) or not market_data_source.strip():
                    raise ValueError("market_data_source is required when a provider is injected")
                provider_map["default"] = (market_data_provider, market_data_source)
            selected_provider = configured_provider
            self.market_data_registry = MarketDataProviderRegistry.from_mapping(
                provider_map,
                selected_provider=selected_provider,
            )
            self.market_analysis_service = None
            self.market_monitor = None
            self.tenant_market_monitor = None
            self.timeframe_worker_status = {
                "market": "NOT_CONFIGURED",
                "account": "NOT_CONFIGURED",
            }
            selected = self.market_data_registry.selected()
            self.mt5_relay_store = (
                selected.provider if selected is not None and selected.provider_id == "mt5_relay" else None
            )
            if selected is not None:
                self.market_analysis_service = StandaloneMarketAnalysisService(
                    provider=selected.provider,
                    source=selected.source,
                    intelligence=self.intelligence,
                    decision_sink=lambda record, context=None: self.tenant_decision_memory.save(
                        context or self.local_tenant_context, record
                    ),
                    signal_evidence_sink=self.signal_evidence_store.record_signal,
                    signal_outcome_sink=self.signal_outcome_store.resolve_pending_for_candle,
                    market_data_provenance=_market_data_provenance_for_provider(selected.provider_id),
                    signal_source_id=f"{selected.provider_id}:{selected.source}",
                    market_snapshot_sink=persist_market_snapshot,
                    news_context_provider=read_cached_news_context,
                    calendar_context_provider=calendar_context_provider,
                    provider_status_provider=lambda: self.market_data_registry.status(
                        probe_account_mode=False
                    ),
                    provider_id=selected.provider_id,
                )

                def publish_market_change(event: dict[str, Any]) -> None:
                    result = event["result"]
                    self.timeframe_cycle_store.record_cycle(
                        event["tenant_context"],
                        source_id=f"{selected.provider_id}:{selected.source}",
                        symbol=event["symbol"], timeframe=event["timeframe"],
                        candle_at=event["candle_at"],
                        observed_at=datetime.now(timezone.utc).isoformat(),
                        result=result,
                    )
                    signal = str(result.get("signal", "AGUARDAR"))
                    previous = event.get("previous_signal")
                    if signal == previous:
                        return
                    if signal == "AGUARDAR" and previous in (None, "AGUARDAR"):
                        return
                    symbol = event["symbol"]
                    timeframe = event["timeframe"]
                    candle_at = event["candle_at"]
                    notification = EcosystemNotification(
                        notification_id=f"market:{symbol}:{timeframe}:{candle_at}:{signal}",
                        kind=NotificationKind.MARKET,
                        severity=NotificationSeverity.IMPORTANT,
                        title=f"Mudança de sinal: {symbol} {timeframe} — {signal}",
                        message=(
                            f"O ciclo {timeframe} de {symbol} foi atualizado. Sinal: {signal}. "
                            "Revisão manual necessária; nenhuma ordem foi enviada."
                        ),
                        requires_attention=True,
                    )
                    # Deliver only to the owner bound to this subscription.
                    # Never write a remote user's event to the legacy global inbox.
                    self.ecosystem_service.publish_tenant_notification(
                        event["tenant_context"], notification
                    )

                if getattr(market_timeframe_storage, "worker_lease_isolation_verified", True) is False:
                    self.timeframe_worker_status["market"] = (
                        "BLOCKED_SCOPED_WORKER_IDENTITY_AND_LEASE_API_REQUIRED"
                    )
                else:
                    self.market_monitor = MarketTimeframeMonitor(
                        None if market_timeframe_storage is not None
                        else self.runtime_dir / "market-timeframe-monitor.sqlite3",
                        self.market_analysis_service,
                        on_result=publish_market_change,
                        default_context=self.local_tenant_context,
                        storage=market_timeframe_storage,
                    )
                    self.market_monitor.start()
                    self.timeframe_worker_status["market"] = "RUNNING"

            def build_account_analyzer(session, context):
                return StandaloneMarketAnalysisService(
                    provider=session.adapter,
                    source=session.source,
                    intelligence=self.intelligence,
                    decision_sink=lambda record, owner=None: self.tenant_decision_memory.save(
                        owner or context, record
                    ),
                    signal_evidence_sink=self.signal_evidence_store.record_signal,
                    signal_outcome_sink=self.signal_outcome_store.resolve_pending_for_candle,
                    market_data_provenance=_market_data_provenance_for_provider(session.provider_id),
                    signal_source_id=session.connection_id,
                    market_snapshot_sink=persist_market_snapshot,
                    news_context_provider=read_cached_news_context,
                    calendar_context_provider=calendar_context_provider,
                )

            def publish_account_market_change(event: dict[str, Any]) -> None:
                result = event["result"]
                self.timeframe_cycle_store.record_cycle(
                    event["tenant_context"],
                    source_id=event["connection_id"],
                    symbol=event["symbol"], timeframe=event["timeframe"],
                    candle_at=event["candle_at"],
                    observed_at=datetime.now(timezone.utc).isoformat(),
                    result=result,
                )
                signal = str(result.get("signal", "AGUARDAR"))
                previous = event.get("previous_signal")
                if signal == previous or (signal == "AGUARDAR" and previous in (None, "AGUARDAR")):
                    return
                symbol = event["symbol"]
                timeframe = event["timeframe"]
                connection_id = event["connection_id"]
                candle_at = event["candle_at"]
                notification = EcosystemNotification(
                    notification_id=f"market:{connection_id}:{symbol}:{timeframe}:{candle_at}:{signal}",
                    kind=NotificationKind.MARKET,
                    severity=NotificationSeverity.IMPORTANT,
                    title=f"{event['provider_id']}: {symbol} {timeframe} — {signal}",
                    message=(
                        f"A conta conectada em {event['provider_id']} atualizou o ciclo "
                        f"{timeframe} de {symbol}. Sinal: {signal}. "
                        "Revisão manual necessária; nenhuma ordem foi enviada."
                    ),
                    requires_attention=True,
                )
                self.ecosystem_service.publish_tenant_notification(
                    event["tenant_context"], notification
                )

            if getattr(tenant_connection_timeframe_storage, "worker_lease_isolation_verified", True) is False:
                self.timeframe_worker_status["account"] = (
                    "BLOCKED_SCOPED_WORKER_IDENTITY_AND_LEASE_API_REQUIRED"
                )
            else:
                self.tenant_market_monitor = TenantConnectionTimeframeMonitor(
                    None if tenant_connection_timeframe_storage is not None
                    else self.runtime_dir / "tenant-connection-timeframe-monitor.sqlite3",
                    self.tenant_market_data_sessions,
                    build_account_analyzer,
                    on_result=publish_account_market_change,
                    storage=tenant_connection_timeframe_storage,
                )
                self.tenant_market_monitor.start()
                self.timeframe_worker_status["account"] = "RUNNING"

            self.conversation_store = _select_assistant_conversation_store(
                self.runtime_dir,
                assistant_conversation_storage,
                shared_storage_required=remote_persistence_required,
            )
            self.assistant = EcosystemAssistant(
                store=self.conversation_store,
                service=self.ecosystem_service,
                fiscal=self.fiscal_reserve,
                fiscal_pending_queue=self.foreign_pending,
                fiscal_domestic_pending_queue=self.domestic_pending,
            )
            self.application = build_standalone_application(
                ecosystem_service=self.ecosystem_service,
                fiscal_reserve=self.fiscal_reserve,
                fiscal_owner_id=self.fiscal_owner_id,
                foreign_pending=self.foreign_pending,
                domestic_pending=self.domestic_pending,
                assistant=self.assistant,
                trusted_identity=configured_identity,
                trusted_tenant_context=self.local_tenant_context,
                intelligence=self.intelligence,
                market_analyzer=self.market_analysis_service,
                market_data_registry=self.market_data_registry,
                market_analysis_context=self.local_tenant_context,
                economic_calendar_store=self.economic_calendar_store,
                strategy_trial_ledger=self.strategy_trial_ledger,
                strategy_trial_context=self.local_tenant_context,
                market_snapshot_store=self.market_snapshot_store,
                operation_learning_store=self.operation_learning_store,
                tenant_learning_state_store=self.tenant_learning_state_store,
                tenant_fiscal_store_factory=self.tenant_fiscal_store_factory,
                tenant_ecosystem_state_store=self.tenant_state,
                remote_access_required=remote_notification_runtime,
            )
            if self.economic_calendar_worker is not None:
                self.economic_calendar_worker.start()
            provider_status = self.news_provider.status()
            if news_evidence_correlator is not None and bool(provider_status.get("configured")):
                try:
                    news_interval = float(
                        os.getenv("CONTROLADOR_NEWS_POLL_INTERVAL_SECONDS", "60")
                    )
                except ValueError as exc:
                    raise RuntimeError(
                        "CONTROLADOR_NEWS_POLL_INTERVAL_SECONDS deve ser numérico"
                    ) from exc
                def publish_high_impact_news(item, evidence, classification) -> None:
                    assets = ", ".join(classification.get("affected_assets", [])) or "ativos não determinados"
                    published_at = getattr(item, "published_at", None) or "horário não informado"
                    source = getattr(item, "source", None) or evidence.get("source_host", "fonte não identificada")
                    article_url = getattr(item, "url", None) or ""
                    notification = EcosystemNotification(
                        notification_id=f"news:{evidence['evidence_id']}",
                        kind=NotificationKind.MARKET,
                        severity=NotificationSeverity.IMPORTANT,
                        title=f"Notícia de alto impacto: {str(getattr(item, 'title', ''))[:120]}",
                        message=(
                            "Triagem automática de manchete — ainda não é fato verificado nem previsão de preço. "
                            f"Possíveis ativos relacionados: {assets}. Fonte: {source}. "
                            f"Publicação: {published_at}. Link: {article_url}"
                        ),
                        requires_attention=True,
                    )
                    # Persist in the existing single-user notification center
                    # consumed by the current app/API, and in the tenant inbox/
                    # outbox used by the owner-scoped delivery boundary.
                    self.ecosystem_service.publish_notification(notification)

                self.news_polling_worker = NewsPollingWorker(
                    self.news_provider,
                    news_evidence_correlator,
                    interval_seconds=news_interval,
                    limit=50,
                    on_evidence=publish_high_impact_news,
                )
                self.news_polling_worker.start()
            self.ecosystem_service.news_polling_worker = self.news_polling_worker
            self.ecosystem_service.news_polling_managed = True
        except Exception:
            workers = (
                (getattr(self, "market_monitor", None), "worker_running"),
                (getattr(self, "tenant_market_monitor", None), "worker_running"),
                (getattr(self, "tenant_oauth_refresh_worker", None), "running"),
                (getattr(self, "tenant_notification_worker", None), "running"),
                (getattr(self, "tenant_push_receipt_maintenance_worker", None), "running"),
                (getattr(self, "notification_worker", None), "running"),
                (getattr(self, "backup_scheduler", None), "worker_running"),
                (getattr(self, "economic_calendar_worker", None), "worker_running"),
                (getattr(self, "news_polling_worker", None), "worker_running"),
            )
            still_running = _cleanup_failed_startup(self.process_lock, workers)
            if not still_running:
                self.closed = True
            raise

    @classmethod
    def from_environment(
        cls,
        *,
        provider_secret_resolver: Any | None = None,
        provider_adapter_factories: Mapping[str, Any] | None = None,
        tenant_notification_sink: Any | None = None,
        tenant_notification_owner_provider: Any | None = None,
        tenant_notification_owner_validator: Any | None = None,
        tenant_notification_owner_outbox_factory: Any | None = None,
        tenant_push_subscription_registry: Any | None = None,
        tenant_push_public_key_provider: Any | None = None,
        tenant_push_receipt_service: Any | None = None,
        tenant_push_receipt_context_provider: Any | None = None,
        tenant_push_receipt_context_validator: Any | None = None,
        tenant_push_allowed_origin: str | None = None,
        postgres_assertion_signer_factory: Any | None = None,
    ) -> "StandaloneRuntime":
        enabled = lambda name: os.getenv(name, "").strip().lower() in {"1", "true", "yes"}
        remote_required = enabled("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        multi_tenant_storage_required = enabled("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED")
        storage_flags = {
            "tenant_fiscal_storage": "CONTROLADOR_TENANT_FISCAL_POSTGRES_ENABLED",
            "assistant_conversation_storage": "CONTROLADOR_ASSISTANT_CONVERSATIONS_POSTGRES_ENABLED",
            "tenant_market_snapshot_storage": "CONTROLADOR_MARKET_SNAPSHOT_POSTGRES_ENABLED",
            "tenant_strategy_trial_storage": "CONTROLADOR_STRATEGY_TRIAL_POSTGRES_ENABLED",
            "tenant_operation_learning_storage": "CONTROLADOR_OPERATION_LEARNING_POSTGRES_ENABLED",
            "tenant_connection_timeframe_storage": "CONTROLADOR_ACCOUNT_TIMEFRAME_POSTGRES_ENABLED",
            "market_timeframe_storage": "CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED",
            "economic_calendar_store": "CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED",
            "tenant_state_storage": "CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED",
            "tenant_provider_connection_storage": "CONTROLADOR_PROVIDER_CONNECTIONS_POSTGRES_ENABLED",
            "tenant_decision_memory_storage": "CONTROLADOR_DECISION_MEMORY_POSTGRES_ENABLED",
            "tenant_timeframe_cycle_storage": "CONTROLADOR_TIMEFRAME_CYCLES_POSTGRES_ENABLED",
            "news_evidence_storage": "CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED",
        }
        selected = {key: enabled(flag) for key, flag in storage_flags.items()}
        if remote_required:
            # Remote access is never a partial PostgreSQL rollout: build every
            # classified tenant repository or fail closed at the storage gate.
            selected = {key: True for key in storage_flags}
        if remote_required and not os.getenv("CONTROLADOR_POSTGRES_DSN", "").strip():
            raise RuntimeError(
                "remote access requires tenant-scoped durable PostgreSQL storage; "
                "SQLite fallback is forbidden"
            )
        if remote_required and (
            not callable(getattr(provider_secret_resolver, "resolve", None))
            or not isinstance(provider_adapter_factories, Mapping)
            or not provider_adapter_factories
        ):
            raise RuntimeError(
                "remote access requires a host-injected secret manager resolver and "
                "trusted provider adapter factories; no vendor is selected by this runtime"
            )
        if remote_required:
            missing_oidc = [
                name for name in (
                    "CONTROLADOR_OIDC_ISSUER",
                    "CONTROLADOR_OIDC_AUDIENCE",
                    "CONTROLADOR_OIDC_JWKS_URL",
                )
                if not os.getenv(name, "").strip()
            ]
            if missing_oidc:
                raise RuntimeError(
                    "remote access requires verified OIDC issuer, audience and JWKS configuration: "
                    + ", ".join(missing_oidc)
                )
        if remote_required and not selected["assistant_conversation_storage"]:
            raise RuntimeError(
                "remote access requires tenant-scoped durable PostgreSQL assistant history; "
                "SQLite fallback is forbidden"
            )
        provider_ids = os.getenv("CONTROLADOR_MARKET_DATA_PROVIDERS", "").strip()
        if not remote_required and not any(selected.values()) and not provider_ids:
            return cls()

        kwargs: dict[str, Any] = {}
        if provider_secret_resolver is not None:
            kwargs["provider_secret_resolver"] = provider_secret_resolver
        if provider_adapter_factories is not None:
            kwargs["provider_adapter_factories"] = provider_adapter_factories
        if postgres_assertion_signer_factory is not None:
            kwargs["postgres_assertion_signer_factory"] = postgres_assertion_signer_factory
        push_injections = {
            "tenant_notification_sink": tenant_notification_sink,
            "tenant_notification_owner_provider": tenant_notification_owner_provider,
            "tenant_notification_owner_validator": tenant_notification_owner_validator,
            "tenant_notification_owner_outbox_factory": tenant_notification_owner_outbox_factory,
            "tenant_push_subscription_registry": tenant_push_subscription_registry,
            "tenant_push_public_key_provider": tenant_push_public_key_provider,
            "tenant_push_receipt_service": tenant_push_receipt_service,
            "tenant_push_receipt_context_provider": tenant_push_receipt_context_provider,
            "tenant_push_receipt_context_validator": tenant_push_receipt_context_validator,
            "tenant_push_allowed_origin": tenant_push_allowed_origin,
        }
        kwargs.update({name: value for name, value in push_injections.items() if value is not None})
        if provider_ids:
            from integration.standalone_market_data_providers import (
                build_configured_market_data_providers,
            )
            kwargs["market_data_providers"] = build_configured_market_data_providers(
                provider_ids
            )
            selected_provider = os.getenv(
                "CONTROLADOR_SELECTED_MARKET_DATA_PROVIDER", ""
            ).strip()
            if selected_provider:
                kwargs["selected_market_data_provider"] = selected_provider

        connection_factory = None
        if remote_required or any(selected.values()):
            from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory
            connection_factory = EnvironmentPostgresConnectionFactory.from_environment()
        if remote_required:
            from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory
            from security.postgres_tenant_membership import PostgresTenantMembershipStore
            identity_factory = EnvironmentPostgresConnectionFactory.from_environment(
                dsn_variable="CONTROLADOR_POSTGRES_IDENTITY_DSN",
                application_name="controlador-identity",
            )
            membership_store = PostgresTenantMembershipStore(identity_factory)
            # Runtime identity connections verify the deployed schema; they
            # never apply DDL or use the membership-administration role.
            membership_store.initialize_schema()
            kwargs["tenant_membership_resolver"] = membership_store
        if any(selected.values()):
            if not remote_required:
                raise RuntimeError(
                    "PostgreSQL tenant storage requires the verified remote OIDC boundary; "
                    "local single-user requests cannot use the shared tenant database"
                )
            from integration.postgres_tenant_connection_timeframe_storage import (
                PostgresTenantConnectionTimeframeStorage,
            )
            from security.postgres_tenant_context import PostgresTenantAssertionConnectionFactory
            scoped_connection_factory = PostgresTenantAssertionConnectionFactory(
                connection_factory
            )
            if selected["news_evidence_storage"]:
                from integration.postgres_news_evidence_store import PostgresNewsEvidenceStore
                from security.postgres_tenant_context import BoundPostgresTenantAssertionConnectionFactory

                news_issuer = os.getenv("CONTROLADOR_OIDC_ISSUER", "").strip()
                news_tenant_id = os.getenv("CONTROLADOR_NEWS_SERVICE_TENANT_ID", "").strip()
                news_subject_id = os.getenv("CONTROLADOR_NEWS_SERVICE_SUBJECT_ID", "").strip()
                if not all((news_issuer, news_tenant_id, news_subject_id)):
                    raise RuntimeError(
                        "shared PostgreSQL news evidence requires the configured OIDC issuer "
                        "and dedicated CONTROLADOR_NEWS_SERVICE_TENANT_ID/SUBJECT_ID"
                    )
                if not os.getenv("CONTROLADOR_NEWS_SOURCE_POLICIES", "").strip():
                    raise RuntimeError(
                        "shared PostgreSQL news evidence requires trusted CONTROLADOR_NEWS_SOURCE_POLICIES"
                    )
                if (
                    news_tenant_id == "local-single-user"
                    or news_subject_id == os.getenv("CONTROLADOR_SINGLE_USER_IDENTITY", "").strip()
                ):
                    raise RuntimeError(
                        "shared news evidence must use a dedicated system tenant and subject"
                    )
                news_signer = _resolve_news_assertion_signer(
                    postgres_assertion_signer_factory,
                    expected_issuer=news_issuer,
                )
                news_service_context = TenantContext(news_tenant_id, news_subject_id)
                news_connection_factory = BoundPostgresTenantAssertionConnectionFactory(
                    scoped_connection_factory,
                    news_signer,
                    tenant_id=news_service_context.tenant_id,
                    subject_id=news_service_context.subject_id,
                )
                kwargs["news_evidence_context"] = news_service_context
                kwargs["news_evidence_storage"] = PostgresNewsEvidenceStore(
                    news_connection_factory,
                    tenant_id=news_service_context.tenant_id,
                    subject_id=news_service_context.subject_id,
                )
            worker_connection_factory = None
            if os.getenv("CONTROLADOR_POSTGRES_WORKER_DSN", "").strip():
                worker_connection_factory = EnvironmentPostgresConnectionFactory.from_environment(
                    dsn_variable="CONTROLADOR_POSTGRES_WORKER_DSN",
                    application_name="controlador-timeframe-claim-worker",
                )
            worker_data_connection_factory = None
            if os.getenv("CONTROLADOR_POSTGRES_WORKER_DATA_DSN", "").strip():
                worker_data_connection_factory = EnvironmentPostgresConnectionFactory.from_environment(
                    dsn_variable="CONTROLADOR_POSTGRES_WORKER_DATA_DSN",
                    application_name="controlador-timeframe-data-worker",
                )
            shared_storage = PostgresTenantConnectionTimeframeStorage(
                scoped_connection_factory,
                schema_connection_factory=connection_factory,
                worker_connection_factory=worker_connection_factory,
                worker_data_connection_factory=worker_data_connection_factory,
            )
            # The app role performs catalog/policy verification only. DDL is
            # reserved for the separately controlled schema migration identity.
            shared_storage.initialize_schema()

            # Reuse the existing PostgreSQL adapters for credentials,
            # TradingView, signal evidence and tenant notification delivery.
            # Schema verification uses the unwrapped application identity;
            # request operations continue through the tenant assertion wrapper.
            from integration.postgres_tenant_oauth_state import PostgresTenantOAuthStateStorage
            from integration.postgres_tenant_oauth_token_storage import PostgresTenantOAuthTokenStorage
            from integration.postgres_tenant_mt5_relay_token_storage import PostgresTenantMT5RelayTokenStorage
            from integration.postgres_tenant_tradingview_webhook_storage import PostgresTenantTradingViewWebhookStorage
            from integration.postgres_tenant_tradingview_alert_storage import PostgresTenantTradingViewAlertStorage
            from integration.postgres_tenant_signal_evidence_storage import PostgresTenantSignalEvidenceStorage
            from core.postgres_tenant_notification_outbox import PostgresTenantNotificationOutbox

            remote_adapters = {
                "tenant_oauth_state_storage": PostgresTenantOAuthStateStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_oauth_token_storage": PostgresTenantOAuthTokenStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_mt5_relay_token_storage": PostgresTenantMT5RelayTokenStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_tradingview_webhook_storage": PostgresTenantTradingViewWebhookStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_tradingview_alert_storage": PostgresTenantTradingViewAlertStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_signal_evidence_storage": PostgresTenantSignalEvidenceStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_notification_outbox": PostgresTenantNotificationOutbox(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
            }
            for adapter in remote_adapters.values():
                adapter.initialize_schema()
            kwargs.update(remote_adapters)

            if selected["assistant_conversation_storage"]:
                from assistant.postgres_conversation_store import PostgresAssistantConversationStore
                kwargs["assistant_conversation_storage"] = PostgresAssistantConversationStore(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                )
            if selected["economic_calendar_store"]:
                calendar_ingester_dsn = os.getenv(
                    "CONTROLADOR_POSTGRES_CALENDAR_INGESTER_DSN", ""
                ).strip()
                if not calendar_ingester_dsn:
                    raise RuntimeError(
                        "PostgreSQL economic calendar requires the dedicated "
                        "CONTROLADOR_POSTGRES_CALENDAR_INGESTER_DSN; SQLite fallback is forbidden"
                    )
                from integration.postgres_economic_calendar_store import PostgresEconomicCalendarStore
                calendar_ingester_factory = EnvironmentPostgresConnectionFactory.from_environment(
                    dsn_variable="CONTROLADOR_POSTGRES_CALENDAR_INGESTER_DSN",
                    application_name="controlador-economic-calendar-ingester",
                )
                kwargs["economic_calendar_store"] = PostgresEconomicCalendarStore(
                    connection_factory,
                    calendar_ingester_factory,
                )
            for key in (
                "tenant_fiscal_storage",
                "tenant_market_snapshot_storage",
                "tenant_strategy_trial_storage",
                "tenant_operation_learning_storage",
                "tenant_connection_timeframe_storage",
                "market_timeframe_storage",
            ):
                if selected[key]:
                    kwargs[key] = shared_storage
            generic_tenant_keys = _GENERIC_POSTGRES_TENANT_STORAGE_KEYS
            if any(selected.get(key, False) for key in generic_tenant_keys):
                from security.postgres_tenant_storage import PostgresTenantStorage
                generic_tenant_storage = PostgresTenantStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                )
                # shared_storage.initialize_schema() above has already performed
                # read-only catalog verification for this request-scoped factory.
                # The generic store never applies DDL from the runtime login.
                _inject_generic_postgres_tenant_stores(
                    kwargs, generic_tenant_storage, selected
                )
        return cls(**kwargs)

    def close(self) -> None:
        if self.closed:
            return

        # Never release the process-exclusive runtime lock while a background
        # worker is still executing. A blocked provider/sink must not allow a
        # second runtime to open the same SQLite state concurrently.
        workers = (
            (self.market_monitor, "worker_running"),
            (getattr(self, "tenant_market_monitor", None), "worker_running"),
            (getattr(self, "tenant_oauth_refresh_worker", None), "running"),
            (getattr(self, "tenant_notification_worker", None), "running"),
            (getattr(self, "tenant_push_receipt_maintenance_worker", None), "running"),
            (self.notification_worker, "running"),
            (self.backup_scheduler, "worker_running"),
            (getattr(self, "economic_calendar_worker", None), "worker_running"),
            (getattr(self, "news_polling_worker", None), "worker_running"),
        )
        still_running = _stop_workers_and_report_active(workers)

        if still_running:
            names = ", ".join(sorted(still_running))
            raise RuntimeError(
                "runtime shutdown aguardando workers ativos: " + names
            )

        self.process_lock.release()
        self.closed = True

    def __enter__(self) -> "StandaloneRuntime":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
    runtime_dir: str | Path, *, shared_storage_required: bool
):
    """Keep the legacy process-global SQLite state store local-only."""
    if type(shared_storage_required) is not bool:
        raise TypeError("shared_storage_required must be a boolean")
    if shared_storage_required:
        return None
    return EcosystemStateStore(Path(runtime_dir) / "ecosystem-state.sqlite3")


def _select_assistant_conversation_store(
    runtime_dir: str | Path,
    storage,
    *,
    shared_storage_required: bool,
):
    """Select tenant-scoped shared history or local-only SQLite, never silently fall back."""
    if type(shared_storage_required) is not bool:
        raise TypeError("shared_storage_required must be a boolean")
    if storage is None:
        if shared_storage_required:
            raise RuntimeError(
                "shared assistant conversation storage is required; SQLite fallback is forbidden"
            )
        return AssistantConversationStore(Path(runtime_dir) / "assistant-conversations.sqlite3")
    if not all(
        callable(getattr(storage, name, None))
        for name in ("initialize_schema", "list", "history", "append", "delete")
    ):
        raise TypeError("assistant conversation storage adapter is incomplete")
    storage.initialize_schema()
    if shared_storage_required and getattr(storage, "ready_for_production", False) is not True:
        raise RuntimeError(
            "shared assistant conversation storage must attest production durability"
        )
    return storage


def _build_legacy_notification_outbox(runtime_dir: str | Path, *, shared_storage_required: bool):
    """Keep the process-global SQLite outbox out of shared-storage runtimes."""
    if type(shared_storage_required) is not bool:
        raise TypeError("shared_storage_required must be a boolean")
    if shared_storage_required:
        return None
    return PersistentNotificationOutbox(Path(runtime_dir) / "notification-outbox.sqlite3")


def _build_tenant_notification_worker(
    *,
    outbox: Any,
    sink: Any,
    owner_provider: Any,
    owner_validator: Any,
    owner_outbox_factory: Any,
    remote_required: bool,
    external: bool,
):
    """Select the owner-bound worker for remote delivery, preserving local simulation.

    Remote delivery must never fall back to the legacy single-outbox worker.
    A dedicated external process can call run_forever() on the returned worker.
    """
    owner_dependencies = (owner_provider, owner_validator, owner_outbox_factory)
    configured = tuple(value is not None for value in owner_dependencies)
    if any(configured) and not all(configured):
        raise ValueError(
            "owner-scoped notification worker requires owner provider, validator and outbox factory"
        )
    if sink is None:
        if any(configured):
            raise ValueError("owner-scoped notification worker requires a delivery sink")
        return None
    if all(configured):
        worker = TenantNotificationOwnerOutboxWorker(
            owner_provider,
            owner_validator,
            owner_outbox_factory,
            sink,
        )
    else:
        if remote_required:
            raise RuntimeError(
                "remote notification delivery requires owner-scoped provider, validator and bound outbox factory"
            )
        if outbox is None:
            raise ValueError("local notification delivery requires an outbox")
        worker = TenantNotificationOutboxWorker(outbox, sink)
    if remote_required and not external:
        raise RuntimeError(
            "remote notification worker must run as a separately supervised process"
        )
    if not external:
        worker.start()
    return worker


def _validate_push_delivery_gate(
    *,
    required: bool,
    notification_sink: Any,
    owner_provider: Any,
    owner_validator: Any,
    owner_outbox_factory: Any,
    subscription_registry: Any,
    public_key_provider: Any,
    receipt_service: Any,
    receipt_context_provider: Any,
    receipt_context_validator: Any,
    allowed_origin: str | None,
) -> None:
    if not required:
        return
    required_callables = {
        "tenant_notification_owner_provider": owner_provider,
        "tenant_notification_owner_validator": owner_validator,
        "tenant_notification_owner_outbox_factory": owner_outbox_factory,
        "tenant_push_public_key_provider": public_key_provider,
        "tenant_push_receipt_context_provider": receipt_context_provider,
        "tenant_push_receipt_context_validator": receipt_context_validator,
    }
    missing = [name for name, value in required_callables.items() if not callable(value)]
    if notification_sink is None or not (
        callable(notification_sink) or callable(getattr(notification_sink, "send", None))
    ):
        missing.append("tenant_notification_sink")
    if subscription_registry is None or getattr(
        subscription_registry, "production_durable", False
    ) is not True:
        missing.append("production-durable tenant_push_subscription_registry")
    readiness = getattr(receipt_service, "verify_readiness", None)
    if not callable(readiness):
        missing.append("tenant_push_receipt_service.verify_readiness")
    else:
        try:
            proof = readiness()
        except Exception:
            proof = None
        if not isinstance(proof, Mapping) or (
            proof.get("backend_durable") is not True
            or proof.get("encryption_key_available") is not True
        ):
            missing.append("secret-managed durable device receipt storage")
    parsed = urlsplit(allowed_origin or "")
    if (
        parsed.scheme != "https" or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
    ):
        missing.append("HTTPS tenant_push_allowed_origin")
    if missing:
        raise RuntimeError(
            "device push delivery blocked: missing or unverified dependencies: "
            + ", ".join(missing)
        )


class StandaloneRuntime:
    """Owns one durable single-user runtime and its process-exclusive lock.

    This runtime intentionally does not instantiate MT5, a broker executor or
    the legacy operational runtime. Market-data adapters must be injected and
    validated separately before the Analysis area can produce a market reading.
    """

    def __init__(
        self,
        runtime_dir: str | Path | None = None,
        *,
        market_data_provider=None,
        market_data_source: str | None = None,
        market_data_providers: Mapping[str, tuple[Any, str]] | None = None,
        selected_market_data_provider: str | None = None,
        notification_sink=None,
        tenant_notification_sink=None,
        tenant_notification_owner_provider=None,
        tenant_notification_owner_validator=None,
        tenant_notification_owner_outbox_factory=None,
        tenant_push_subscription_registry=None,
        tenant_push_public_key_provider=None,
        tenant_push_receipt_service=None,
        tenant_push_receipt_context_provider=None,
        tenant_push_receipt_context_validator=None,
        tenant_push_allowed_origin: str | None = None,
        provider_secret_resolver=None,
        provider_adapter_factories: Mapping[str, Any] | None = None,
        ctrader_oauth_cipher=None,
        ctrader_oauth_http_client=None,
        ctrader_oauth_exchange_code=None,
        ctrader_oauth_refresh_tokens=None,
        ctrader_oauth_client_id: str | None = None,
        ctrader_oauth_redirect_uri: str | None = None,
        ctrader_refresh_lease_provider=None,
        ctrader_transport_factory=None,
        economic_calendar_worker=None,
        economic_calendar_store=None,
        news_evidence_correlator=None,
        news_evidence_storage=None,
        news_evidence_context: TenantContext | None = None,
        assistant_conversation_storage=None,
        tenant_market_snapshot_storage=None,
        tenant_strategy_trial_storage=None,
        tenant_operation_learning_storage=None,
        tenant_state_storage=None,
        tenant_notification_outbox=None,
        tenant_provider_connection_storage=None,
        tenant_decision_memory_storage=None,
        tenant_oauth_state_storage=None,
        tenant_oauth_token_storage=None,
        tenant_mt5_relay_token_storage=None,
        tenant_tradingview_webhook_storage=None,
        tenant_tradingview_alert_storage=None,
        tenant_signal_evidence_storage=None,
        tenant_connection_timeframe_storage=None,
        market_timeframe_storage=None,
        tenant_timeframe_cycle_storage=None,
        tenant_fiscal_storage=None,
        tenant_membership_resolver=None,
        postgres_assertion_signer_factory=None,
    ) -> None:
        if postgres_assertion_signer_factory is not None and not callable(postgres_assertion_signer_factory):
            raise TypeError("postgres_assertion_signer_factory must be a trusted callable")
        # This check runs before runtime directories, locks, SQLite files or
        # workers are created, and also covers direct constructor callers.
        economic_calendar_adapter = (
            economic_calendar_store
            if economic_calendar_store is not None
            else getattr(getattr(economic_calendar_worker, "service", None), "store", None)
        )
        remote_access_required = (
            os.getenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower()
            in {"1", "true", "yes"}
        )
        remote_persistence_required = (
            os.getenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", "").strip().lower()
            in {"1", "true", "yes"}
            or remote_access_required
        )
        # The tenant adapters below do not yet replace the runtime's legacy
        # global fiscal/state/decision/notification stores. Reject remote
        # startup before creating directories, locks, SQLite files or workers.
        validate_remote_legacy_store_boundary(
            required=remote_persistence_required,
            disabled_stores=(
                (
                    "legacy_global_learning_state",
                    "legacy_decision_history",
                    "legacy_notification_outbox",
                )
                if remote_access_required else ()
            ),
        )
        validate_multi_tenant_storage_gate(
            required=(
                os.getenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", "").strip().lower()
                in {"1", "true", "yes"}
                or os.getenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower()
                in {"1", "true", "yes"}
            ),
            configured_adapters={
                "tenant_fiscal_storage": tenant_fiscal_storage,
                "assistant_conversation_storage": assistant_conversation_storage,
                "tenant_market_snapshot_storage": tenant_market_snapshot_storage,
                "tenant_strategy_trial_storage": tenant_strategy_trial_storage,
                "tenant_operation_learning_storage": tenant_operation_learning_storage,
                "tenant_connection_timeframe_storage": tenant_connection_timeframe_storage,
                "market_timeframe_storage": market_timeframe_storage,
                "economic_calendar_store": economic_calendar_adapter,
                "tenant_state_storage": tenant_state_storage,
                "tenant_provider_connection_storage": tenant_provider_connection_storage,
                "tenant_decision_memory_storage": tenant_decision_memory_storage,
                "tenant_timeframe_cycle_storage": tenant_timeframe_cycle_storage,
                "news_evidence_storage": news_evidence_storage,
                "tenant_notification_outbox": tenant_notification_outbox,
                "tenant_oauth_state_storage": tenant_oauth_state_storage,
                "tenant_oauth_token_storage": tenant_oauth_token_storage,
                "tenant_mt5_relay_token_storage": tenant_mt5_relay_token_storage,
                "tenant_tradingview_webhook_storage": tenant_tradingview_webhook_storage,
                "tenant_tradingview_alert_storage": tenant_tradingview_alert_storage,
                "tenant_signal_evidence_storage": tenant_signal_evidence_storage,
                "tenant_membership_resolver": tenant_membership_resolver,
            },
        )

        _validate_push_delivery_gate(
            required=(
                os.getenv("CONTROLADOR_PUSH_DELIVERY_REQUIRED", "").strip().lower()
                in {"1", "true", "yes"}
                or os.getenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower()
                in {"1", "true", "yes"}
            ),
            notification_sink=tenant_notification_sink,
            owner_provider=tenant_notification_owner_provider,
            owner_validator=tenant_notification_owner_validator,
            owner_outbox_factory=tenant_notification_owner_outbox_factory,
            subscription_registry=tenant_push_subscription_registry,
            public_key_provider=tenant_push_public_key_provider,
            receipt_service=tenant_push_receipt_service,
            receipt_context_provider=tenant_push_receipt_context_provider,
            receipt_context_validator=tenant_push_receipt_context_validator,
            allowed_origin=tenant_push_allowed_origin,
        )

        configured_identity = os.getenv("CONTROLADOR_SINGLE_USER_IDENTITY", "").strip()
        if not configured_identity:
            raise RuntimeError("CONTROLADOR_SINGLE_USER_IDENTITY precisa estar configurada")

        # The current runtime uses local SQLite and process-local adapters.
        # Fail closed when the deployment declares multiple replicas; readiness
        # must not rely on operators remembering an undocumented topology limit.
        # Shared-persistence mode is also incompatible with this SQLite
        # runtime, even when remote HTTP access has not been enabled yet.
        # Do not let the multi-tenant gate pass and then create global SQLite
        # repositories (fiscal reserve, legacy state, leases or worker stores).
        self.deployment_topology = validate_single_replica_sqlite_topology(
            remote_access_required=remote_persistence_required
        )

        self.runtime_dir = Path(
            runtime_dir or os.getenv("CONTROLADOR_RUNTIME_DIR", ".runtime-standalone")
        ).resolve()
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.process_lock = RuntimeProcessLock(self.runtime_dir / "standalone-app.lock")
        self.process_lock.acquire()
        self.closed = False
        # Host-owned factory keeps PostgreSQL RLS signing material outside the runtime.
        # It may return a rotating signer backed by the deployment secret manager.
        self.postgres_assertion_signer_factory = postgres_assertion_signer_factory
        self.tenant_push_subscription_registry = tenant_push_subscription_registry
        if tenant_push_receipt_service is not None and not callable(
            getattr(tenant_push_receipt_service, "acknowledge", None)
        ):
            self.process_lock.release()
            raise TypeError("tenant_push_receipt_service must implement acknowledge")
        self.tenant_push_receipt_service = tenant_push_receipt_service
        if tenant_push_receipt_context_provider is not None and not callable(tenant_push_receipt_context_provider):
            self.process_lock.release()
            raise TypeError("tenant_push_receipt_context_provider must be callable")
        if tenant_push_receipt_context_validator is not None and not callable(tenant_push_receipt_context_validator):
            self.process_lock.release()
            raise TypeError("tenant_push_receipt_context_validator must be a trusted callable")
        if (tenant_push_receipt_context_provider is None) != (tenant_push_receipt_context_validator is None):
            self.process_lock.release()
            raise ValueError("receipt maintenance requires both owner provider and trusted validator")
        if tenant_push_receipt_context_provider is not None and tenant_push_receipt_service is None:
            self.process_lock.release()
            raise ValueError("receipt maintenance requires tenant_push_receipt_service")
        self.tenant_push_receipt_maintenance_worker = None
        self.tenant_push_allowed_origin = (
            tenant_push_allowed_origin
            or os.getenv("CONTROLADOR_PUSH_RECEIPT_ALLOWED_ORIGIN", "").strip()
            or None
        )
        # Explicitly track injected persistence adapters. Presence is not proof
        # of durability, health, tenant isolation, or backup/restore coverage.
        self.injected_storage_adapters = {
            name: adapter for name, adapter in {
                "tenant_state": tenant_state_storage,
                "tenant_notification_outbox": tenant_notification_outbox,
                "news_evidence": news_evidence_storage,
                "assistant_conversations": assistant_conversation_storage,
                "market_snapshots": tenant_market_snapshot_storage,
                "strategy_trials": tenant_strategy_trial_storage,
                "operation_learning": tenant_operation_learning_storage,
                "provider_connections": tenant_provider_connection_storage,
                "decision_memory": tenant_decision_memory_storage,
                "oauth_state": tenant_oauth_state_storage,
                "oauth_tokens": tenant_oauth_token_storage,
                "mt5_relay_tokens": tenant_mt5_relay_token_storage,
                "tradingview_webhook_secrets": tenant_tradingview_webhook_storage,
                "tradingview_alerts": tenant_tradingview_alert_storage,
                "signal_evidence": tenant_signal_evidence_storage,
                "tenant_market_data": tenant_connection_timeframe_storage,
                "market_timeframe": market_timeframe_storage,
                "timeframe_cycles": tenant_timeframe_cycle_storage,
                "tenant_fiscal": tenant_fiscal_storage,
                "tenant_membership": tenant_membership_resolver,
            }.items() if adapter is not None
        }
        if tenant_push_public_key_provider is not None and not callable(tenant_push_public_key_provider):
            self.process_lock.release()
            raise TypeError("tenant_push_public_key_provider must be callable")
        self.tenant_push_public_key_provider = tenant_push_public_key_provider
        self.economic_calendar_worker = economic_calendar_worker
        self.news_polling_worker = None
        if economic_calendar_worker is not None and not all(
            callable(getattr(economic_calendar_worker, name, None))
            for name in ("start", "stop", "status")
        ):
            self.process_lock.release()
            raise TypeError("economic_calendar_worker must implement start, stop and status")
        self.economic_calendar_store = (
            economic_calendar_store
            if economic_calendar_store is not None
            else getattr(getattr(economic_calendar_worker, "service", None), "store", None)
        )
        try:
            if self.economic_calendar_store is not None:
                initialize_calendar_schema = getattr(self.economic_calendar_store, "initialize_schema", None)
                if not callable(initialize_calendar_schema):
                    raise TypeError("economic calendar store must implement initialize_schema")
                initialize_calendar_schema()
                if getattr(self.economic_calendar_store, "storage", None) is not None:
                    self.injected_storage_adapters["economic_calendar"] = self.economic_calendar_store.storage
            _validate_runtime_store_location(
                self.economic_calendar_store, self.runtime_dir, "economic-calendar.sqlite3"
            )
            # The process lock must be held before local migrations or
            # repositories touch the SQLite runtime. Remote fiscal requests
            # resolve only through the verified tenant-scoped shared adapter.
            (
                self.fiscal_owner_id,
                self.fiscal_reserve,
                self.foreign_pending,
                self.domestic_pending,
            ) = _select_local_fiscal_repositories(
                self.runtime_dir,
                shared_storage_required=remote_persistence_required,
            )

            ecosystem_state_store = _select_ecosystem_state_store(
                self.runtime_dir,
                shared_storage_required=remote_persistence_required,
            )
            tenant_storage = (
                None
                if remote_persistence_required
                else SQLiteTenantStorage(self.runtime_dir / "tenant-state.sqlite3")
            )
            # This storage backs tenant preferences/notifications and the
            # request-scoped Study adapter. Remote mode routes Study state,
            # decision history and notifications through tenant-scoped stores;
            # legacy global documents are not loaded or written.
            # Other local repositories remain subject to the remote storage gate.
            selected_tenant_state_storage = _select_tenant_state_storage(
                tenant_storage, tenant_state_storage
            )
            self.tenant_state = TenantScopedEcosystemState(selected_tenant_state_storage)
            # Study reads use the same tenant/subject storage boundary as other
            # repositories; request handlers must still supply verified context.
            self.tenant_learning_state_store = TenantScopedLearningStateStore(
                selected_tenant_state_storage
            )
            cycle_storage = (
                tenant_timeframe_cycle_storage
                if remote_persistence_required
                else (tenant_timeframe_cycle_storage or tenant_storage)
            )
            if cycle_storage is None:
                raise TypeError(
                    "tenant timeframe-cycle storage is required; SQLite fallback is forbidden"
                )
            self.timeframe_cycle_store = TenantTimeframeCycleStore(cycle_storage)
            selected_provider_connection_storage = _select_provider_connection_storage(
                tenant_storage, tenant_provider_connection_storage
            )
            self.tenant_provider_connections = TenantProviderConnectionRegistry(
                selected_provider_connection_storage
            )
            if ctrader_oauth_http_client is not None:
                if ctrader_oauth_exchange_code is not None or ctrader_oauth_refresh_tokens is not None:
                    raise RuntimeError("use ctrader_oauth_http_client ou callbacks separados, não ambos")
                ctrader_oauth_exchange_code = getattr(ctrader_oauth_http_client, "exchange_code", None)
                ctrader_oauth_refresh_tokens = getattr(ctrader_oauth_http_client, "refresh_tokens", None)
                if ctrader_transport_factory is None:
                    ctrader_transport_factory = getattr(
                        ctrader_oauth_http_client, "create_readonly_transport", None
                    )
            ctrader_oauth_configured = any((
                ctrader_oauth_cipher is not None,
                ctrader_oauth_http_client is not None,
                ctrader_oauth_exchange_code is not None,
                ctrader_oauth_refresh_tokens is not None,
                ctrader_oauth_client_id is not None,
                ctrader_oauth_redirect_uri is not None,
            ))
            self.tenant_ctrader_oauth_service = None
            self.tenant_ctrader_account_service = None
            self.tenant_ctrader_token_vault = None
            self.tenant_oauth_refresh_worker = None
            ctrader_token_vault = None
            if ctrader_oauth_configured:
                if any(value is None for value in (
                    ctrader_oauth_cipher, ctrader_oauth_exchange_code,
                    ctrader_oauth_refresh_tokens, ctrader_oauth_client_id,
                    ctrader_oauth_redirect_uri,
                )):
                    raise RuntimeError(
                        "cTrader OAuth exige cipher KMS, cliente de troca, client_id e redirect_uri"
                    )
                ctrader_state_vault = TenantOAuthStateVault(
                    None if tenant_oauth_state_storage is not None
                    else self.runtime_dir / "tenant-ctrader-oauth-state.sqlite3",
                    self.tenant_provider_connections,
                    storage=tenant_oauth_state_storage,
                )
                ctrader_token_vault = TenantOAuthTokenVault(
                    None if tenant_oauth_token_storage is not None
                    else self.runtime_dir / "tenant-ctrader-oauth-tokens.sqlite3",
                    self.tenant_provider_connections,
                    ctrader_oauth_cipher,
                    storage=tenant_oauth_token_storage,
                )
                self.tenant_ctrader_token_vault = ctrader_token_vault
                self.tenant_ctrader_oauth_service = TenantCTraderOAuthService(
                    self.tenant_provider_connections,
                    ctrader_state_vault,
                    ctrader_token_vault,
                    client_id=ctrader_oauth_client_id,
                    redirect_uri=ctrader_oauth_redirect_uri,
                    exchange_code=ctrader_oauth_exchange_code,
                    refresh_tokens=ctrader_oauth_refresh_tokens,
                    refresh_lease_provider=ctrader_refresh_lease_provider,
                    on_tokens_stored=lambda owner: self.tenant_oauth_refresh_worker.register_owner(owner),
                )
            if self.tenant_ctrader_oauth_service is not None:
                self.tenant_oauth_refresh_worker = TenantOAuthRefreshWorkerManager(
                    self.tenant_ctrader_token_vault,
                    self.tenant_ctrader_oauth_service,
                    max_owners=100,
                    poll_interval_seconds=60,
                    refresh_within_seconds=900,
                )
            self.tenant_market_data_sessions = TenantMarketDataSessionRegistry(
                self.tenant_provider_connections
            )
            if ctrader_transport_factory is not None:
                if not callable(ctrader_transport_factory) or ctrader_token_vault is None:
                    raise RuntimeError("cTrader account selection requires OAuth token vault and trusted transport factory")
                self.tenant_ctrader_account_service = TenantCTraderAccountService(
                    self.tenant_provider_connections,
                    self.tenant_market_data_sessions,
                    ctrader_token_vault,
                    transport_factory=ctrader_transport_factory,
                    oauth_service=self.tenant_ctrader_oauth_service,
                )
            self.tenant_mt5_relay_token_vault = TenantMT5RelayTokenVault(
                None if tenant_mt5_relay_token_storage is not None
                else self.runtime_dir / "tenant-mt5-relay-tokens.sqlite3",
                self.tenant_provider_connections,
                storage=tenant_mt5_relay_token_storage,
            )
            self.tenant_mt5_relay_token_resolver = self.tenant_mt5_relay_token_vault
            self.tenant_mt5_relay_registry = TenantMT5RelayRegistry(
                self.tenant_provider_connections,
                self.runtime_dir / "tenant-mt5-relays",
                self.tenant_mt5_relay_token_vault.source_id,
                sessions=self.tenant_market_data_sessions,
            )
            self.tenant_mt5_relay_onboarding = TenantMT5RelayOnboardingService(
                self.tenant_provider_connections, self.tenant_mt5_relay_token_vault
            )
            self.tenant_tradingview_webhook_vault = TenantTradingViewWebhookVault(
                None if tenant_tradingview_webhook_storage is not None
                else self.runtime_dir / "tenant-tradingview-webhook-secrets.sqlite3",
                self.tenant_provider_connections,
                storage=tenant_tradingview_webhook_storage,
            )
            self.tenant_tradingview_webhook_onboarding = TenantTradingViewWebhookOnboardingService(
                self.tenant_provider_connections, self.tenant_tradingview_webhook_vault
            )
            def publish_tradingview_alert(context, event):
                notification = EcosystemNotification(
                    notification_id=f"tradingview:{event['connection_id']}:{event['event_id']}",
                    kind=NotificationKind.MARKET,
                    severity=NotificationSeverity.IMPORTANT,
                    title=f"Alerta TradingView: {event['ticker']} — {event['action']}",
                    message=(
                        f"TradingView enviou um alerta {event['action']} para {event['ticker']} "
                        f"no intervalo {event['interval']}. Evento recebido e armazenado; "
                        "nenhuma ordem foi enviada."
                    ),
                    requires_attention=True,
                )
                self.ecosystem_service.publish_tenant_notification(context, notification)

            self.tenant_tradingview_alert_inbox = TenantTradingViewAlertInbox(
                None if tenant_tradingview_alert_storage is not None
                else self.runtime_dir / "tenant-tradingview-alerts.sqlite3",
                self.tenant_provider_connections,
                self.tenant_tradingview_webhook_vault,
                on_event=publish_tradingview_alert,
                storage=tenant_tradingview_alert_storage,
            )
            self.tenant_provider_connection_service = TenantProviderConnectionService(
                self.tenant_provider_connections,
                self.tenant_market_data_sessions,
                secret_resolver=provider_secret_resolver,
                adapter_factories=provider_adapter_factories,
            )
            selected_decision_memory_storage = _select_tenant_decision_memory_storage(
                tenant_storage, tenant_decision_memory_storage
            )
            self.tenant_decision_memory = TenantScopedDecisionMemory(
                selected_decision_memory_storage
            )
            self.local_tenant_context = TenantContext(
                tenant_id="local-single-user",
                subject_id=configured_identity,
            )
            self.signal_evidence_store = TenantSignalEvidenceStore(
                None if tenant_signal_evidence_storage is not None
                else self.runtime_dir / "tenant-signal-evidence.sqlite3",
                storage=tenant_signal_evidence_storage,
            )
            self.signal_outcome_store = TenantSignalOutcomeStore(
                self.signal_evidence_store
            )
            # Share the already allowlisted and backed-up signal-evidence database.
            self.strategy_trial_ledger = (
                TenantStrategyTrialLedger(self.runtime_dir / "tenant-signal-evidence.sqlite3")
                if tenant_strategy_trial_storage is None
                else TenantStrategyTrialLedger(storage=tenant_strategy_trial_storage)
            )
            # Post-operation notes are durably retained per tenant/subject.
            # Caller-matched outcomes remain investigation-only and cannot train.
            self.operation_learning_store = (
                TenantOperationLearningStore(self.runtime_dir / "tenant-signal-evidence.sqlite3")
                if tenant_operation_learning_storage is None
                else TenantOperationLearningStore(storage=tenant_operation_learning_storage)
            )
            self.post_demo_learning_boundary = PostDemoLearningBoundary(
                store=self.operation_learning_store
            )
            self.market_snapshot_store = (
                TenantMarketSnapshotStore(self.runtime_dir / "tenant-signal-evidence.sqlite3")
                if tenant_market_snapshot_storage is None
                else TenantMarketSnapshotStore(storage=tenant_market_snapshot_storage)
            )
            _validate_runtime_store_location(
                self.market_snapshot_store, self.runtime_dir, "tenant-signal-evidence.sqlite3"
            )
            def persist_market_snapshot(snapshot, owner, snapshot_id, source_id):
                return self.market_snapshot_store.record(
                    owner, snapshot_id=snapshot_id, source_id=source_id, snapshot=snapshot
                )
            # Rebuild configured generic provider sessions only after a fresh
            # tenant-scoped vault resolution and provider handshake.
            self.provider_recovery_status = self.tenant_provider_connection_service.reconnect_available(
                self.local_tenant_context
            )
            self.ctrader_recovery_status = []
            if self.tenant_oauth_refresh_worker is not None:
                for refresh_owner in self.tenant_ctrader_token_vault.list_refresh_owners(limit=100):
                    self.tenant_oauth_refresh_worker.register_owner(refresh_owner)
            if self.tenant_ctrader_account_service is not None:
                self.ctrader_recovery_status = (
                    self.tenant_ctrader_account_service.reconnect_available(
                        self.local_tenant_context
                    )
                )
            # Prepared owner-sharded fiscal repositories are available as an
            # internal primitive; remote HTTP requests remain fail-closed until
            # trusted identity, durable storage and recovery are production-ready.
            self.tenant_fiscal_store_factory = TenantFiscalStoreFactory(
                self.runtime_dir,
                storage=tenant_fiscal_storage,
                require_shared_storage=remote_persistence_required,
            )
            if tenant_membership_resolver is not None:
                if not callable(getattr(tenant_membership_resolver, "is_active", None)):
                    raise TypeError("tenant membership resolver must implement is_active")
                initialize_memberships = getattr(tenant_membership_resolver, "initialize_schema", None)
                if callable(initialize_memberships):
                    initialize_memberships()
            self.tenant_membership_resolver = tenant_membership_resolver
            membership_connection_factory = getattr(
                tenant_membership_resolver, "connection_factory", None
            )
            if membership_connection_factory is None:
                membership_connection_factory = next(
                    (
                        getattr(adapter, "connection_factory", None)
                        for adapter in self.injected_storage_adapters.values()
                        if getattr(adapter, "connection_factory", None) is not None
                    ),
                    None,
                )
            self.postgres_connection_factory = membership_connection_factory
            if membership_connection_factory is not None:
                self.injected_storage_adapters["postgres_connection"] = membership_connection_factory
            # Available to trusted, explicitly addressed event producers.
            # No global broadcast or automatic legacy-event migration occurs.
            self.tenant_notification_dispatcher = TenantNotificationDispatcher(
                self.tenant_state,
                outbox=tenant_notification_outbox,
            )
            self.notification_outbox = _build_legacy_notification_outbox(
                self.runtime_dir,
                shared_storage_required=remote_persistence_required,
            )
            self.tenant_notification_worker_external = (
                os.getenv("CONTROLADOR_TENANT_NOTIFICATION_WORKER_EXTERNAL", "")
                .strip().lower() in {"1", "true", "yes"}
            )
            remote_notification_runtime = os.getenv(
                "CONTROLADOR_REMOTE_ACCESS_REQUIRED", ""
            ).strip().lower() in {"1", "true", "yes"}
            self.tenant_notification_worker = _build_tenant_notification_worker(
                outbox=self.tenant_notification_dispatcher.outbox,
                sink=tenant_notification_sink,
                owner_provider=tenant_notification_owner_provider,
                owner_validator=tenant_notification_owner_validator,
                owner_outbox_factory=tenant_notification_owner_outbox_factory,
                remote_required=remote_notification_runtime,
                external=self.tenant_notification_worker_external,
            )
            self.tenant_push_receipt_maintenance_worker_external = (
                os.getenv("CONTROLADOR_TENANT_PUSH_RECEIPT_MAINTENANCE_EXTERNAL", "")
                .strip().lower() in {"1", "true", "yes"}
            )
            self.tenant_push_receipt_maintenance_worker = None
            if tenant_push_receipt_service is not None and tenant_push_receipt_context_provider is not None:
                self.tenant_push_receipt_maintenance_worker = TenantPushReceiptMaintenanceWorker(
                    tenant_push_receipt_service,
                    tenant_push_receipt_context_provider,
                    tenant_push_receipt_context_validator,
                )
                if not self.tenant_push_receipt_maintenance_worker_external:
                    self.tenant_push_receipt_maintenance_worker.start()
            # The legacy global outbox is retained read-only for historical
            # inspection/backup. New events use the tenant dispatcher above;
            # never start a second delivery worker that could replay duplicates.
            self.notification_worker = None
            self.legacy_notification_worker_status = (
                "DISABLED_TENANT_OUTBOX_IS_CANONICAL"
                if notification_sink is not None
                else "NOT_CONFIGURED"
            )
            self.backup_scheduler = None
            backup_enabled = os.getenv(
                "CONTROLADOR_AUTOMATIC_BACKUP_ENABLED", ""
            ).strip().lower() in {"1", "true", "yes"}
            offsite_backup_enabled = os.getenv(
                "CONTROLADOR_OFFSITE_BACKUP_ENABLED", ""
            ).strip().lower() in {"1", "true", "yes"}
            if offsite_backup_enabled and not backup_enabled:
                raise RuntimeError(
                    "offsite backup requires CONTROLADOR_AUTOMATIC_BACKUP_ENABLED=1"
                )
            if backup_enabled:
                backup_dir_value = os.getenv("CONTROLADOR_BACKUP_DIR", "").strip()
                if not backup_dir_value:
                    raise RuntimeError(
                        "CONTROLADOR_BACKUP_DIR é obrigatório quando backups automáticos estão habilitados"
                    )
                interval_value = os.getenv(
                    "CONTROLADOR_BACKUP_INTERVAL_SECONDS", "86400"
                ).strip()
                try:
                    backup_interval = int(interval_value)
                except ValueError as exc:
                    raise RuntimeError(
                        "CONTROLADOR_BACKUP_INTERVAL_SECONDS deve ser um inteiro"
                    ) from exc
                backup_service = SQLiteBackupService(
                    self.runtime_dir, backup_dir_value
                )
                tenant_fiscal_backup_service = TenantFiscalBackupService(
                    self.tenant_fiscal_store_factory,
                    backup_dir_value,
                    shared_postgres_connection_factory=self.postgres_connection_factory,
                )
                offsite_backup_service = None
                if offsite_backup_enabled:
                    aws_backup_service = build_aws_offsite_backup_service_from_environment()
                    restore_drill_enabled = os.getenv(
                        "CONTROLADOR_BACKUP_RESTORE_DRILL_ENABLED", ""
                    ).strip().lower() in {"1", "true", "yes"}
                    offsite_backup_service = EncryptedSQLiteOffsiteBackupReplicator(
                        aws_backup_service,
                        backup_directories={
                            "runtime_databases": Path(backup_dir_value),
                            "additional_1": Path(backup_dir_value),
                        },
                        restore_drill_enabled=restore_drill_enabled,
                    )
                    self.injected_storage_adapters["offsite_backup"] = offsite_backup_service
                self.backup_scheduler = SQLiteBackupScheduler(
                    backup_service,
                    additional_backup_services=(tenant_fiscal_backup_service,),
                    offsite_backup_service=offsite_backup_service,
                    interval_seconds=backup_interval,
                )
                self.backup_scheduler.start()
            self.news_evidence_context = news_evidence_context or self.local_tenant_context
            self.news_evidence_shared = news_evidence_storage is not None and news_evidence_context is not None
            if self.news_evidence_shared and (
                self.news_evidence_context.tenant_id == "local-single-user"
                or self.news_evidence_context.subject_id == self.local_tenant_context.subject_id
            ):
                raise PermissionError(
                    "shared public news evidence requires a dedicated system identity, not the local user"
                )
            if news_evidence_correlator is None:
                news_evidence_correlator = build_news_evidence_from_environment(
                    runtime_dir=self.runtime_dir,
                    tenant_id=self.news_evidence_context.tenant_id,
                    subject_id=self.news_evidence_context.subject_id,
                    store_adapter=news_evidence_storage,
                )
            if news_evidence_correlator is not None:
                evidence_store = getattr(news_evidence_correlator, "store", None)
                if evidence_store is not None and (
                    getattr(evidence_store, "tenant_id", None) != self.news_evidence_context.tenant_id
                    or getattr(evidence_store, "subject_id", None) != self.news_evidence_context.subject_id
                ):
                    raise PermissionError(
                        "news evidence store must match its explicitly configured service identity"
                    )
                _validate_runtime_store_location(
                    evidence_store, self.runtime_dir, "news-evidence.sqlite3"
                )
            self.ecosystem_service = EcosystemService(
                # Remote mode must not even load global decision or Study history.
                decision_store=(
                    None if remote_notification_runtime
                    else DecisionStore(str(self.runtime_dir / "decision-memory.sqlite3"))
                ),
                learning_state_store=(
                    None if remote_notification_runtime
                    else LearningStateStore(ecosystem_state_store)
                ),
                legacy_learning_disabled=remote_notification_runtime,
                legacy_decision_history_disabled=remote_notification_runtime,
                # The tenant dispatcher owns remote notification reads/writes;
                # never hydrate or enqueue the legacy process-global inbox.
                notification_state_store=(
                    None if remote_notification_runtime else ecosystem_state_store
                ),
                notification_outbox=(
                    None if remote_notification_runtime else self.notification_outbox
                ),
                legacy_notifications_disabled=remote_notification_runtime,
                news_provider=RSSNewsProvider.from_environment(),
                news_evidence_correlator=news_evidence_correlator,
                tenant_decision_memory=self.tenant_decision_memory,
                default_tenant_context=self.local_tenant_context,
                tenant_notification_dispatcher=self.tenant_notification_dispatcher,
            )
            self.news_provider = self.ecosystem_service.news
            calendar_context_provider = CachedEconomicCalendarContextProvider(
                self.economic_calendar_store, self.economic_calendar_worker
            )
            def read_cached_news_context(symbol: str) -> dict[str, Any]:
                # Never trigger ad-hoc network reads from a market-analysis
                # cycle. The managed worker owns collection; analysis consumes
                # only its cached, owner-scoped evidence snapshot.
                if not self.ecosystem_service.news_polling_managed:
                    return {
                        "live": False,
                        "evidence_processing": {"status": "WORKER_NOT_CONFIGURED", "records": []},
                    }
                return self.ecosystem_service.news_status(limit=50, symbol=symbol)

            self.intelligence = UnifiedIntelligence(
                senior_context=self.ecosystem_service.senior_context
            )
            provider_map = dict(market_data_providers or {})
            configured_provider_list = (
                os.getenv("CONTROLADOR_MARKET_DATA_PROVIDERS", "").strip()
                or os.getenv("CONTROLADOR_MARKET_DATA_PROVIDER", "").strip()
                or ""
            )
            configured_provider = (
                selected_market_data_provider
                or os.getenv("CONTROLADOR_SELECTED_MARKET_DATA_PROVIDER", "").strip()
                or os.getenv("CONTROLADOR_MARKET_DATA_PROVIDER", "").strip()
                or None
            )
            if configured_provider == "icmarkets_mt5_demo":
                configured_provider = "mt5_demo"
            if not provider_map and market_data_provider is None:
                provider_map = build_configured_market_data_providers(
                    configured_provider_list or configured_provider
                )
            if configured_provider is None and provider_map:
                configured_provider = next(iter(provider_map))
            if market_data_provider is not None:
                if provider_map:
                    raise ValueError("use market_data_provider or market_data_providers, not both")
                if not isinstance(market_data_source, str) or not market_data_source.strip():
                    raise ValueError("market_data_source is required when a provider is injected")
                provider_map["default"] = (market_data_provider, market_data_source)
            selected_provider = configured_provider
            self.market_data_registry = MarketDataProviderRegistry.from_mapping(
                provider_map,
                selected_provider=selected_provider,
            )
            self.market_analysis_service = None
            self.market_monitor = None
            self.tenant_market_monitor = None
            self.timeframe_worker_status = {
                "market": "NOT_CONFIGURED",
                "account": "NOT_CONFIGURED",
            }
            selected = self.market_data_registry.selected()
            self.mt5_relay_store = (
                selected.provider if selected is not None and selected.provider_id == "mt5_relay" else None
            )
            if selected is not None:
                self.market_analysis_service = StandaloneMarketAnalysisService(
                    provider=selected.provider,
                    source=selected.source,
                    intelligence=self.intelligence,
                    decision_sink=lambda record, context=None: self.tenant_decision_memory.save(
                        context or self.local_tenant_context, record
                    ),
                    signal_evidence_sink=self.signal_evidence_store.record_signal,
                    signal_outcome_sink=self.signal_outcome_store.resolve_pending_for_candle,
                    market_data_provenance=_market_data_provenance_for_provider(selected.provider_id),
                    signal_source_id=f"{selected.provider_id}:{selected.source}",
                    market_snapshot_sink=persist_market_snapshot,
                    news_context_provider=read_cached_news_context,
                    calendar_context_provider=calendar_context_provider,
                    provider_status_provider=lambda: self.market_data_registry.status(
                        probe_account_mode=False
                    ),
                    provider_id=selected.provider_id,
                )

                def publish_market_change(event: dict[str, Any]) -> None:
                    result = event["result"]
                    self.timeframe_cycle_store.record_cycle(
                        event["tenant_context"],
                        source_id=f"{selected.provider_id}:{selected.source}",
                        symbol=event["symbol"], timeframe=event["timeframe"],
                        candle_at=event["candle_at"],
                        observed_at=datetime.now(timezone.utc).isoformat(),
                        result=result,
                    )
                    signal = str(result.get("signal", "AGUARDAR"))
                    previous = event.get("previous_signal")
                    if signal == previous:
                        return
                    if signal == "AGUARDAR" and previous in (None, "AGUARDAR"):
                        return
                    symbol = event["symbol"]
                    timeframe = event["timeframe"]
                    candle_at = event["candle_at"]
                    notification = EcosystemNotification(
                        notification_id=f"market:{symbol}:{timeframe}:{candle_at}:{signal}",
                        kind=NotificationKind.MARKET,
                        severity=NotificationSeverity.IMPORTANT,
                        title=f"Mudança de sinal: {symbol} {timeframe} — {signal}",
                        message=(
                            f"O ciclo {timeframe} de {symbol} foi atualizado. Sinal: {signal}. "
                            "Revisão manual necessária; nenhuma ordem foi enviada."
                        ),
                        requires_attention=True,
                    )
                    # Deliver only to the owner bound to this subscription.
                    # Never write a remote user's event to the legacy global inbox.
                    self.ecosystem_service.publish_tenant_notification(
                        event["tenant_context"], notification
                    )

                if getattr(market_timeframe_storage, "worker_lease_isolation_verified", True) is False:
                    self.timeframe_worker_status["market"] = (
                        "BLOCKED_SCOPED_WORKER_IDENTITY_AND_LEASE_API_REQUIRED"
                    )
                else:
                    self.market_monitor = MarketTimeframeMonitor(
                        None if market_timeframe_storage is not None
                        else self.runtime_dir / "market-timeframe-monitor.sqlite3",
                        self.market_analysis_service,
                        on_result=publish_market_change,
                        default_context=self.local_tenant_context,
                        storage=market_timeframe_storage,
                    )
                    self.market_monitor.start()
                    self.timeframe_worker_status["market"] = "RUNNING"

            def build_account_analyzer(session, context):
                return StandaloneMarketAnalysisService(
                    provider=session.adapter,
                    source=session.source,
                    intelligence=self.intelligence,
                    decision_sink=lambda record, owner=None: self.tenant_decision_memory.save(
                        owner or context, record
                    ),
                    signal_evidence_sink=self.signal_evidence_store.record_signal,
                    signal_outcome_sink=self.signal_outcome_store.resolve_pending_for_candle,
                    market_data_provenance=_market_data_provenance_for_provider(session.provider_id),
                    signal_source_id=session.connection_id,
                    market_snapshot_sink=persist_market_snapshot,
                    news_context_provider=read_cached_news_context,
                    calendar_context_provider=calendar_context_provider,
                )

            def publish_account_market_change(event: dict[str, Any]) -> None:
                result = event["result"]
                self.timeframe_cycle_store.record_cycle(
                    event["tenant_context"],
                    source_id=event["connection_id"],
                    symbol=event["symbol"], timeframe=event["timeframe"],
                    candle_at=event["candle_at"],
                    observed_at=datetime.now(timezone.utc).isoformat(),
                    result=result,
                )
                signal = str(result.get("signal", "AGUARDAR"))
                previous = event.get("previous_signal")
                if signal == previous or (signal == "AGUARDAR" and previous in (None, "AGUARDAR")):
                    return
                symbol = event["symbol"]
                timeframe = event["timeframe"]
                connection_id = event["connection_id"]
                candle_at = event["candle_at"]
                notification = EcosystemNotification(
                    notification_id=f"market:{connection_id}:{symbol}:{timeframe}:{candle_at}:{signal}",
                    kind=NotificationKind.MARKET,
                    severity=NotificationSeverity.IMPORTANT,
                    title=f"{event['provider_id']}: {symbol} {timeframe} — {signal}",
                    message=(
                        f"A conta conectada em {event['provider_id']} atualizou o ciclo "
                        f"{timeframe} de {symbol}. Sinal: {signal}. "
                        "Revisão manual necessária; nenhuma ordem foi enviada."
                    ),
                    requires_attention=True,
                )
                self.ecosystem_service.publish_tenant_notification(
                    event["tenant_context"], notification
                )

            if getattr(tenant_connection_timeframe_storage, "worker_lease_isolation_verified", True) is False:
                self.timeframe_worker_status["account"] = (
                    "BLOCKED_SCOPED_WORKER_IDENTITY_AND_LEASE_API_REQUIRED"
                )
            else:
                self.tenant_market_monitor = TenantConnectionTimeframeMonitor(
                    None if tenant_connection_timeframe_storage is not None
                    else self.runtime_dir / "tenant-connection-timeframe-monitor.sqlite3",
                    self.tenant_market_data_sessions,
                    build_account_analyzer,
                    on_result=publish_account_market_change,
                    storage=tenant_connection_timeframe_storage,
                )
                self.tenant_market_monitor.start()
                self.timeframe_worker_status["account"] = "RUNNING"

            self.conversation_store = _select_assistant_conversation_store(
                self.runtime_dir,
                assistant_conversation_storage,
                shared_storage_required=remote_persistence_required,
            )
            self.assistant = EcosystemAssistant(
                store=self.conversation_store,
                service=self.ecosystem_service,
                fiscal=self.fiscal_reserve,
                fiscal_pending_queue=self.foreign_pending,
                fiscal_domestic_pending_queue=self.domestic_pending,
            )
            self.application = build_standalone_application(
                ecosystem_service=self.ecosystem_service,
                fiscal_reserve=self.fiscal_reserve,
                fiscal_owner_id=self.fiscal_owner_id,
                foreign_pending=self.foreign_pending,
                domestic_pending=self.domestic_pending,
                assistant=self.assistant,
                trusted_identity=configured_identity,
                trusted_tenant_context=self.local_tenant_context,
                intelligence=self.intelligence,
                market_analyzer=self.market_analysis_service,
                market_data_registry=self.market_data_registry,
                market_analysis_context=self.local_tenant_context,
                economic_calendar_store=self.economic_calendar_store,
                strategy_trial_ledger=self.strategy_trial_ledger,
                strategy_trial_context=self.local_tenant_context,
                market_snapshot_store=self.market_snapshot_store,
                operation_learning_store=self.operation_learning_store,
                tenant_learning_state_store=self.tenant_learning_state_store,
                tenant_fiscal_store_factory=self.tenant_fiscal_store_factory,
                tenant_ecosystem_state_store=self.tenant_state,
                remote_access_required=remote_notification_runtime,
            )
            if self.economic_calendar_worker is not None:
                self.economic_calendar_worker.start()
            provider_status = self.news_provider.status()
            if news_evidence_correlator is not None and bool(provider_status.get("configured")):
                try:
                    news_interval = float(
                        os.getenv("CONTROLADOR_NEWS_POLL_INTERVAL_SECONDS", "60")
                    )
                except ValueError as exc:
                    raise RuntimeError(
                        "CONTROLADOR_NEWS_POLL_INTERVAL_SECONDS deve ser numérico"
                    ) from exc
                def publish_high_impact_news(item, evidence, classification) -> None:
                    assets = ", ".join(classification.get("affected_assets", [])) or "ativos não determinados"
                    published_at = getattr(item, "published_at", None) or "horário não informado"
                    source = getattr(item, "source", None) or evidence.get("source_host", "fonte não identificada")
                    article_url = getattr(item, "url", None) or ""
                    notification = EcosystemNotification(
                        notification_id=f"news:{evidence['evidence_id']}",
                        kind=NotificationKind.MARKET,
                        severity=NotificationSeverity.IMPORTANT,
                        title=f"Notícia de alto impacto: {str(getattr(item, 'title', ''))[:120]}",
                        message=(
                            "Triagem automática de manchete — ainda não é fato verificado nem previsão de preço. "
                            f"Possíveis ativos relacionados: {assets}. Fonte: {source}. "
                            f"Publicação: {published_at}. Link: {article_url}"
                        ),
                        requires_attention=True,
                    )
                    # Persist in the existing single-user notification center
                    # consumed by the current app/API, and in the tenant inbox/
                    # outbox used by the owner-scoped delivery boundary.
                    self.ecosystem_service.publish_notification(notification)

                self.news_polling_worker = NewsPollingWorker(
                    self.news_provider,
                    news_evidence_correlator,
                    interval_seconds=news_interval,
                    limit=50,
                    on_evidence=publish_high_impact_news,
                )
                self.news_polling_worker.start()
            self.ecosystem_service.news_polling_worker = self.news_polling_worker
            self.ecosystem_service.news_polling_managed = True
        except Exception:
            workers = (
                (getattr(self, "market_monitor", None), "worker_running"),
                (getattr(self, "tenant_market_monitor", None), "worker_running"),
                (getattr(self, "tenant_oauth_refresh_worker", None), "running"),
                (getattr(self, "tenant_notification_worker", None), "running"),
                (getattr(self, "tenant_push_receipt_maintenance_worker", None), "running"),
                (getattr(self, "notification_worker", None), "running"),
                (getattr(self, "backup_scheduler", None), "worker_running"),
                (getattr(self, "economic_calendar_worker", None), "worker_running"),
                (getattr(self, "news_polling_worker", None), "worker_running"),
            )
            still_running = _cleanup_failed_startup(self.process_lock, workers)
            if not still_running:
                self.closed = True
            raise

    @classmethod
    def from_environment(
        cls,
        *,
        provider_secret_resolver: Any | None = None,
        provider_adapter_factories: Mapping[str, Any] | None = None,
        tenant_notification_sink: Any | None = None,
        tenant_notification_owner_provider: Any | None = None,
        tenant_notification_owner_validator: Any | None = None,
        tenant_notification_owner_outbox_factory: Any | None = None,
        tenant_push_subscription_registry: Any | None = None,
        tenant_push_public_key_provider: Any | None = None,
        tenant_push_receipt_service: Any | None = None,
        tenant_push_receipt_context_provider: Any | None = None,
        tenant_push_receipt_context_validator: Any | None = None,
        tenant_push_allowed_origin: str | None = None,
        postgres_assertion_signer_factory: Any | None = None,
    ) -> "StandaloneRuntime":
        enabled = lambda name: os.getenv(name, "").strip().lower() in {"1", "true", "yes"}
        remote_required = enabled("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        multi_tenant_storage_required = enabled("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED")
        storage_flags = {
            "tenant_fiscal_storage": "CONTROLADOR_TENANT_FISCAL_POSTGRES_ENABLED",
            "assistant_conversation_storage": "CONTROLADOR_ASSISTANT_CONVERSATIONS_POSTGRES_ENABLED",
            "tenant_market_snapshot_storage": "CONTROLADOR_MARKET_SNAPSHOT_POSTGRES_ENABLED",
            "tenant_strategy_trial_storage": "CONTROLADOR_STRATEGY_TRIAL_POSTGRES_ENABLED",
            "tenant_operation_learning_storage": "CONTROLADOR_OPERATION_LEARNING_POSTGRES_ENABLED",
            "tenant_connection_timeframe_storage": "CONTROLADOR_ACCOUNT_TIMEFRAME_POSTGRES_ENABLED",
            "market_timeframe_storage": "CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED",
            "economic_calendar_store": "CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED",
            "tenant_state_storage": "CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED",
            "tenant_provider_connection_storage": "CONTROLADOR_PROVIDER_CONNECTIONS_POSTGRES_ENABLED",
            "tenant_decision_memory_storage": "CONTROLADOR_DECISION_MEMORY_POSTGRES_ENABLED",
            "tenant_timeframe_cycle_storage": "CONTROLADOR_TIMEFRAME_CYCLES_POSTGRES_ENABLED",
            "news_evidence_storage": "CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED",
        }
        selected = {key: enabled(flag) for key, flag in storage_flags.items()}
        if remote_required:
            # Remote access is never a partial PostgreSQL rollout: build every
            # classified tenant repository or fail closed at the storage gate.
            selected = {key: True for key in storage_flags}
        if remote_required and not os.getenv("CONTROLADOR_POSTGRES_DSN", "").strip():
            raise RuntimeError(
                "remote access requires tenant-scoped durable PostgreSQL storage; "
                "SQLite fallback is forbidden"
            )
        if remote_required and (
            not callable(getattr(provider_secret_resolver, "resolve", None))
            or not isinstance(provider_adapter_factories, Mapping)
            or not provider_adapter_factories
        ):
            raise RuntimeError(
                "remote access requires a host-injected secret manager resolver and "
                "trusted provider adapter factories; no vendor is selected by this runtime"
            )
        if remote_required:
            missing_oidc = [
                name for name in (
                    "CONTROLADOR_OIDC_ISSUER",
                    "CONTROLADOR_OIDC_AUDIENCE",
                    "CONTROLADOR_OIDC_JWKS_URL",
                )
                if not os.getenv(name, "").strip()
            ]
            if missing_oidc:
                raise RuntimeError(
                    "remote access requires verified OIDC issuer, audience and JWKS configuration: "
                    + ", ".join(missing_oidc)
                )
        if remote_required and not selected["assistant_conversation_storage"]:
            raise RuntimeError(
                "remote access requires tenant-scoped durable PostgreSQL assistant history; "
                "SQLite fallback is forbidden"
            )
        provider_ids = os.getenv("CONTROLADOR_MARKET_DATA_PROVIDERS", "").strip()
        if not remote_required and not any(selected.values()) and not provider_ids:
            return cls()

        kwargs: dict[str, Any] = {}
        if provider_secret_resolver is not None:
            kwargs["provider_secret_resolver"] = provider_secret_resolver
        if provider_adapter_factories is not None:
            kwargs["provider_adapter_factories"] = provider_adapter_factories
        if postgres_assertion_signer_factory is not None:
            kwargs["postgres_assertion_signer_factory"] = postgres_assertion_signer_factory
        push_injections = {
            "tenant_notification_sink": tenant_notification_sink,
            "tenant_notification_owner_provider": tenant_notification_owner_provider,
            "tenant_notification_owner_validator": tenant_notification_owner_validator,
            "tenant_notification_owner_outbox_factory": tenant_notification_owner_outbox_factory,
            "tenant_push_subscription_registry": tenant_push_subscription_registry,
            "tenant_push_public_key_provider": tenant_push_public_key_provider,
            "tenant_push_receipt_service": tenant_push_receipt_service,
            "tenant_push_receipt_context_provider": tenant_push_receipt_context_provider,
            "tenant_push_receipt_context_validator": tenant_push_receipt_context_validator,
            "tenant_push_allowed_origin": tenant_push_allowed_origin,
        }
        kwargs.update({name: value for name, value in push_injections.items() if value is not None})
        if provider_ids:
            from integration.standalone_market_data_providers import (
                build_configured_market_data_providers,
            )
            kwargs["market_data_providers"] = build_configured_market_data_providers(
                provider_ids
            )
            selected_provider = os.getenv(
                "CONTROLADOR_SELECTED_MARKET_DATA_PROVIDER", ""
            ).strip()
            if selected_provider:
                kwargs["selected_market_data_provider"] = selected_provider

        connection_factory = None
        if remote_required or any(selected.values()):
            from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory
            connection_factory = EnvironmentPostgresConnectionFactory.from_environment()
        if remote_required:
            from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory
            from security.postgres_tenant_membership import PostgresTenantMembershipStore
            identity_factory = EnvironmentPostgresConnectionFactory.from_environment(
                dsn_variable="CONTROLADOR_POSTGRES_IDENTITY_DSN",
                application_name="controlador-identity",
            )
            membership_store = PostgresTenantMembershipStore(identity_factory)
            # Runtime identity connections verify the deployed schema; they
            # never apply DDL or use the membership-administration role.
            membership_store.initialize_schema()
            kwargs["tenant_membership_resolver"] = membership_store
        if any(selected.values()):
            if not remote_required:
                raise RuntimeError(
                    "PostgreSQL tenant storage requires the verified remote OIDC boundary; "
                    "local single-user requests cannot use the shared tenant database"
                )
            from integration.postgres_tenant_connection_timeframe_storage import (
                PostgresTenantConnectionTimeframeStorage,
            )
            from security.postgres_tenant_context import PostgresTenantAssertionConnectionFactory
            scoped_connection_factory = PostgresTenantAssertionConnectionFactory(
                connection_factory
            )
            if selected["news_evidence_storage"]:
                from integration.postgres_news_evidence_store import PostgresNewsEvidenceStore
                from security.postgres_tenant_context import BoundPostgresTenantAssertionConnectionFactory

                news_issuer = os.getenv("CONTROLADOR_OIDC_ISSUER", "").strip()
                news_tenant_id = os.getenv("CONTROLADOR_NEWS_SERVICE_TENANT_ID", "").strip()
                news_subject_id = os.getenv("CONTROLADOR_NEWS_SERVICE_SUBJECT_ID", "").strip()
                if not all((news_issuer, news_tenant_id, news_subject_id)):
                    raise RuntimeError(
                        "shared PostgreSQL news evidence requires the configured OIDC issuer "
                        "and dedicated CONTROLADOR_NEWS_SERVICE_TENANT_ID/SUBJECT_ID"
                    )
                if not os.getenv("CONTROLADOR_NEWS_SOURCE_POLICIES", "").strip():
                    raise RuntimeError(
                        "shared PostgreSQL news evidence requires trusted CONTROLADOR_NEWS_SOURCE_POLICIES"
                    )
                if (
                    news_tenant_id == "local-single-user"
                    or news_subject_id == os.getenv("CONTROLADOR_SINGLE_USER_IDENTITY", "").strip()
                ):
                    raise RuntimeError(
                        "shared news evidence must use a dedicated system tenant and subject"
                    )
                news_signer = _resolve_news_assertion_signer(
                    postgres_assertion_signer_factory,
                    expected_issuer=news_issuer,
                )
                news_service_context = TenantContext(news_tenant_id, news_subject_id)
                news_connection_factory = BoundPostgresTenantAssertionConnectionFactory(
                    scoped_connection_factory,
                    news_signer,
                    tenant_id=news_service_context.tenant_id,
                    subject_id=news_service_context.subject_id,
                )
                kwargs["news_evidence_context"] = news_service_context
                kwargs["news_evidence_storage"] = PostgresNewsEvidenceStore(
                    news_connection_factory,
                    tenant_id=news_service_context.tenant_id,
                    subject_id=news_service_context.subject_id,
                )
            worker_connection_factory = None
            if os.getenv("CONTROLADOR_POSTGRES_WORKER_DSN", "").strip():
                worker_connection_factory = EnvironmentPostgresConnectionFactory.from_environment(
                    dsn_variable="CONTROLADOR_POSTGRES_WORKER_DSN",
                    application_name="controlador-timeframe-claim-worker",
                )
            worker_data_connection_factory = None
            if os.getenv("CONTROLADOR_POSTGRES_WORKER_DATA_DSN", "").strip():
                worker_data_connection_factory = EnvironmentPostgresConnectionFactory.from_environment(
                    dsn_variable="CONTROLADOR_POSTGRES_WORKER_DATA_DSN",
                    application_name="controlador-timeframe-data-worker",
                )
            shared_storage = PostgresTenantConnectionTimeframeStorage(
                scoped_connection_factory,
                schema_connection_factory=connection_factory,
                worker_connection_factory=worker_connection_factory,
                worker_data_connection_factory=worker_data_connection_factory,
            )
            # The app role performs catalog/policy verification only. DDL is
            # reserved for the separately controlled schema migration identity.
            shared_storage.initialize_schema()

            # Reuse the existing PostgreSQL adapters for credentials,
            # TradingView, signal evidence and tenant notification delivery.
            # Schema verification uses the unwrapped application identity;
            # request operations continue through the tenant assertion wrapper.
            from integration.postgres_tenant_oauth_state import PostgresTenantOAuthStateStorage
            from integration.postgres_tenant_oauth_token_storage import PostgresTenantOAuthTokenStorage
            from integration.postgres_tenant_mt5_relay_token_storage import PostgresTenantMT5RelayTokenStorage
            from integration.postgres_tenant_tradingview_webhook_storage import PostgresTenantTradingViewWebhookStorage
            from integration.postgres_tenant_tradingview_alert_storage import PostgresTenantTradingViewAlertStorage
            from integration.postgres_tenant_signal_evidence_storage import PostgresTenantSignalEvidenceStorage
            from core.postgres_tenant_notification_outbox import PostgresTenantNotificationOutbox

            remote_adapters = {
                "tenant_oauth_state_storage": PostgresTenantOAuthStateStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_oauth_token_storage": PostgresTenantOAuthTokenStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_mt5_relay_token_storage": PostgresTenantMT5RelayTokenStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_tradingview_webhook_storage": PostgresTenantTradingViewWebhookStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_tradingview_alert_storage": PostgresTenantTradingViewAlertStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_signal_evidence_storage": PostgresTenantSignalEvidenceStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
                "tenant_notification_outbox": PostgresTenantNotificationOutbox(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                ),
            }
            for adapter in remote_adapters.values():
                adapter.initialize_schema()
            kwargs.update(remote_adapters)

            if selected["assistant_conversation_storage"]:
                from assistant.postgres_conversation_store import PostgresAssistantConversationStore
                kwargs["assistant_conversation_storage"] = PostgresAssistantConversationStore(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                )
            if selected["economic_calendar_store"]:
                calendar_ingester_dsn = os.getenv(
                    "CONTROLADOR_POSTGRES_CALENDAR_INGESTER_DSN", ""
                ).strip()
                if not calendar_ingester_dsn:
                    raise RuntimeError(
                        "PostgreSQL economic calendar requires the dedicated "
                        "CONTROLADOR_POSTGRES_CALENDAR_INGESTER_DSN; SQLite fallback is forbidden"
                    )
                from integration.postgres_economic_calendar_store import PostgresEconomicCalendarStore
                calendar_ingester_factory = EnvironmentPostgresConnectionFactory.from_environment(
                    dsn_variable="CONTROLADOR_POSTGRES_CALENDAR_INGESTER_DSN",
                    application_name="controlador-economic-calendar-ingester",
                )
                kwargs["economic_calendar_store"] = PostgresEconomicCalendarStore(
                    connection_factory,
                    calendar_ingester_factory,
                )
            for key in (
                "tenant_fiscal_storage",
                "tenant_market_snapshot_storage",
                "tenant_strategy_trial_storage",
                "tenant_operation_learning_storage",
                "tenant_connection_timeframe_storage",
                "market_timeframe_storage",
            ):
                if selected[key]:
                    kwargs[key] = shared_storage
            generic_tenant_keys = _GENERIC_POSTGRES_TENANT_STORAGE_KEYS
            if any(selected.get(key, False) for key in generic_tenant_keys):
                from security.postgres_tenant_storage import PostgresTenantStorage
                generic_tenant_storage = PostgresTenantStorage(
                    scoped_connection_factory,
                    schema_connection_factory=connection_factory,
                )
                # shared_storage.initialize_schema() above has already performed
                # read-only catalog verification for this request-scoped factory.
                # The generic store never applies DDL from the runtime login.
                _inject_generic_postgres_tenant_stores(
                    kwargs, generic_tenant_storage, selected
                )
        return cls(**kwargs)

    def close(self) -> None:
        if self.closed:
            return

        # Never release the process-exclusive runtime lock while a background
        # worker is still executing. A blocked provider/sink must not allow a
        # second runtime to open the same SQLite state concurrently.
        workers = (
            (self.market_monitor, "worker_running"),
            (getattr(self, "tenant_market_monitor", None), "worker_running"),
            (getattr(self, "tenant_oauth_refresh_worker", None), "running"),
            (getattr(self, "tenant_notification_worker", None), "running"),
            (getattr(self, "tenant_push_receipt_maintenance_worker", None), "running"),
            (self.notification_worker, "running"),
            (self.backup_scheduler, "worker_running"),
            (getattr(self, "economic_calendar_worker", None), "worker_running"),
            (getattr(self, "news_polling_worker", None), "worker_running"),
        )
        still_running = _stop_workers_and_report_active(workers)

        if still_running:
            names = ", ".join(sorted(still_running))
            raise RuntimeError(
                "runtime shutdown aguardando workers ativos: " + names
            )

        self.process_lock.release()
        self.closed = True

    def __enter__(self) -> "StandaloneRuntime":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
