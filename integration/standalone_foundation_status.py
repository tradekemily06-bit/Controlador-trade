"""Read-only integrity checks for the standalone runtime's SQLite foundation."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from integration.postgres_backup_supervisor_readiness import (
    PostgresBackupSupervisorReadinessAdapter,
)


_DATABASES = (
    ("fiscal", "fiscal-reserve.sqlite3", True, {
        "fiscal_reserve_entries": {"entry_id", "owner_id", "category", "entry_type", "realized_result_brl", "reserve_rate", "reserve_amount_brl", "reference", "occurred_on", "created_at", "notes"},
        "fiscal_reserve_settings": {"owner_id", "category", "rate", "rate_source"},
        "fiscal_reserve_pending_foreign": {
            "pending_id", "owner_id", "reference", "original_amount", "original_currency",
            "instrument", "jurisdiction", "occurred_on", "status", "created_at",
        },
        "fiscal_pending_reviews": {
            "review_id", "owner_id", "pending_id", "candidate_classification",
            "confirmed_jurisdiction", "reviewer_name", "reviewer_role",
            "professional_registration", "evidence_reference", "reviewed_on", "created_at",
        },
        "fiscal_reserve_pending_domestic": {
            "pending_id", "owner_id", "reference", "instrument", "occurred_on",
            "status", "created_at",
        },
        "fiscal_domestic_pending_reviews": {
            "review_id", "owner_id", "pending_id", "candidate_classification",
            "confirmed_jurisdiction", "reviewer_name", "reviewer_role",
            "professional_registration", "evidence_reference", "reviewed_on", "created_at",
        },
    }),
    ("ecosystem_state", "ecosystem-state.sqlite3", True, {
        "ecosystem_state": {"key", "value_json"},
    }),
    ("tenant_state", "tenant-state.sqlite3", True, {
        "tenant_state": {"tenant_id", "subject_id", "key", "value_json", "updated_at"},
    }),
    ("tenant_market_data", "tenant-connection-timeframe-monitor.sqlite3", True, {
        "tenant_connection_timeframe_watch": {
            "tenant_id", "subject_id", "connection_id", "symbol", "timeframe",
            "enabled", "created_at", "last_processed_candle", "last_signal",
            "last_status", "last_error",
        },
        "tenant_connection_timeframe_results": {
            "tenant_id", "subject_id", "connection_id", "symbol", "timeframe",
            "candle_at", "result_json", "recorded_at",
        },
        "tenant_connection_timeframe_processing_lease": {
            "lease_key", "owner_token", "expires_at",
        },
        "tenant_connection_notification_outbox": {
            "event_id", "tenant_id", "subject_id", "connection_id", "symbol",
            "timeframe", "candle_at", "result_json", "created_at", "attempts",
            "lease_until", "lease_token", "delivered_at", "dead_at", "last_error",
        },
    }),
    ("mt5_relay_tokens", "tenant-mt5-relay-tokens.sqlite3", True, {
        "tenant_mt5_relay_tokens": {
            "token_hash", "tenant_id", "subject_id", "connection_id",
            "source_id", "created_at", "revoked",
        },
    }),
    ("tradingview_webhook_secrets", "tenant-tradingview-webhook-secrets.sqlite3", True, {
        "tenant_tradingview_webhook_secrets": {
            "secret_hash", "tenant_id", "subject_id", "connection_id", "revoked",
        },
    }),
    ("tenant_tradingview_alerts", "tenant-tradingview-alerts.sqlite3", True, {
        "tenant_tradingview_alert_events": {
            "tenant_id", "subject_id", "connection_id", "event_id", "ticker",
            "interval", "action", "price", "fired_at", "received_at", "payload_json",
        },
    }),
    ("ctrader_oauth_state", "tenant-ctrader-oauth-state.sqlite3", False, {
        "tenant_oauth_states": {
            "state_hash", "tenant_id", "subject_id", "connection_id",
            "provider_id", "expires_at", "consumed_at",
        },
    }),
    ("ctrader_oauth_tokens", "tenant-ctrader-oauth-tokens.sqlite3", False, {
        "tenant_oauth_tokens": {
            "tenant_id", "subject_id", "connection_id", "provider_id",
            "key_id", "ciphertext_b64", "expires_at", "scopes_json",
            "updated_at", "revoked_at",
        },
    }),
    ("notification_outbox", "notification-outbox.sqlite3", True, {
        "notification_outbox": {
            "idempotency_key", "payload_json", "status", "attempts",
            "available_at", "lease_until", "lease_token", "created_at",
            "delivered_at", "last_error",
        },
    }),
    ("decision_memory", "decision-memory.sqlite3", True, {
        "decisions": {"decision_id", "created_at", "symbol", "timeframe", "signal", "score", "confirmed", "reason", "execution_allowed", "outcome", "outcome_source"},
    }),
    ("assistant_conversations", "assistant-conversations.sqlite3", True, {
        "conversations": {"id", "owner", "title", "updated_at"},
        "messages": {"id", "conversation_id", "role", "content", "created_at"},
    }),
    ("market_timeframe_monitor", "market-timeframe-monitor.sqlite3", False, {
        "market_timeframe_watch_v2": {"tenant_id", "subject_id", "symbol", "timeframe", "enabled", "created_at", "last_processed_candle", "last_signal", "last_status", "last_error"},
        "market_timeframe_results_v2": {"tenant_id", "subject_id", "symbol", "timeframe", "candle_at", "result_json", "recorded_at"},
        "market_timeframe_processing_lease": {"lease_key", "owner_token", "expires_at"},
    }),
    ("tenant_signal_evidence", "tenant-signal-evidence.sqlite3", False, {
        "tenant_signal_evidence": {
            "tenant_id", "subject_id", "source_id", "signal_id", "symbol",
            "timeframe", "direction", "model_version", "evidence_score",
            "score_semantics", "candle_close_at", "observed_at", "valid_until",
            "provenance",
        },
        "tenant_operation_learning": {
            "tenant_id", "subject_id", "cycle_id", "note_id",
            "reconciliation_state", "learning_eligible", "payload_json",
            "previous_hash", "record_hash", "recorded_at",
        },
        "tenant_strategy_robustness_assessments": {
            "tenant_id", "subject_id", "experiment_id", "assessment_id",
            "payload_json", "record_hash", "recorded_at",
        },
        "tenant_market_snapshots": {
            "tenant_id", "subject_id", "snapshot_id", "source_id", "symbol",
            "timeframe", "received_at", "first_candle_at", "last_candle_at",
            "candle_count", "payload_json", "payload_sha256", "recorded_at",
        },
    }),
    ("tenant_forecast_audit", "tenant-forecast-audit.sqlite3", False, {
        "tenant_probability_forecasts": {
            "tenant_id", "subject_id", "forecast_id", "symbol", "timeframe",
            "direction", "model_version", "probability", "forecast_at",
            "resolved_at", "outcome", "provenance", "out_of_sample",
        },
    }),
    ("security_audit", "security-audit.sqlite3", False, {
        "security_events": {
            "id", "timestamp", "request_id", "method", "path", "status", "client_hash",
        },
    }),
    ("news_evidence", "news-evidence.sqlite3", False, {
        "tenant_news_evidence": {
            "tenant_id", "subject_id", "evidence_id", "source_id", "fingerprint",
            "published_at", "ingested_at", "payload_json",
        },
    }),
    ("economic_calendar", "economic-calendar.sqlite3", False, {
        "economic_calendar_observations": {
            "source_id", "source_event_id", "observed_at", "scheduled_at",
            "scheduled_date", "status", "impact", "payload_json",
        },
    }),
)


_REQUIRED_TRIGGERS = {
    "tenant_signal_evidence": {
        "trg_tenant_signal_evidence_no_update",
        "trg_tenant_signal_evidence_no_delete",
    },
    "tenant_market_snapshots": {
        "trg_market_snapshots_no_update",
        "trg_market_snapshots_no_delete",
    },
    "tenant_news_evidence": {
        "trg_tenant_news_evidence_no_update",
        "trg_tenant_news_evidence_no_delete",
    },
    "economic_calendar_observations": {
        "trg_economic_calendar_no_update",
        "trg_economic_calendar_no_delete",
    },
}


def _integrity(path: Path, expected_schema: dict[str, set[str]]) -> tuple[str, dict[str, list[str]]]:
    # Read-only URI: readiness must never create, migrate, or mutate a database.
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=2) as connection:
        result = connection.execute("PRAGMA quick_check").fetchone()
        if not result or str(result[0]).lower() != "ok":
            return (str(result[0]) if result else "NO_RESULT"), {}
        foreign_key_violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_violations:
            return f"FOREIGN_KEY_VIOLATIONS:{len(foreign_key_violations)}", {}
        missing: dict[str, list[str]] = {}
        for table, expected_columns in expected_schema.items():
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                missing[table] = ["<table>"]
                continue
            actual_columns = {
                str(row[1])
                for row in connection.execute(f'PRAGMA table_info("{table}")').fetchall()
            }
            absent = sorted(expected_columns - actual_columns)
            if absent:
                missing[table] = absent
            required_triggers = _REQUIRED_TRIGGERS.get(table, set())
            if required_triggers:
                actual_triggers = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                        (table,),
                    ).fetchall()
                }
                absent_triggers = sorted(required_triggers - actual_triggers)
                if absent_triggers:
                    missing[f"{table}::<triggers>"] = absent_triggers
    return "ok", missing


def _injected_adapter_status(runtime: Any) -> list[dict[str, Any]]:
    """Inspect adapter attestations without trusting durability flags.

    Reports are operational attestations, not independent proof. Missing
    evidence is fail-closed and never upgrades production readiness.
    """
    adapters = getattr(runtime, "injected_storage_adapters", None)
    if not isinstance(adapters, dict):
        return []
    required = {
        "health_check_passed": True,
        "tenant_isolation_verified": True,
        "atomicity_verified": True,
        "backup_restore_verified": True,
    }
    results = []
    for name, adapter in sorted(adapters.items()):
        report_fn = getattr(adapter, "readiness_report", None)
        if not callable(report_fn):
            results.append({"id": name, "state": "INJECTED_UNVERIFIED",
                            "reason": "READINESS_REPORT_NOT_IMPLEMENTED",
                            "production_durable_claim_trusted": False})
            continue
        try:
            report = report_fn()
        except Exception as exc:
            results.append({"id": name, "state": "HEALTH_CHECK_FAILED",
                            "reason": type(exc).__name__,
                            "production_durable_claim_trusted": False})
            continue
        if not isinstance(report, dict):
            results.append({"id": name, "state": "INVALID_READINESS_REPORT",
                            "production_durable_claim_trusted": False})
            continue
        missing = [key for key, expected in required.items() if report.get(key) is not expected]
        for key in ("evidence_ref", "checked_at", "provider"):
            if not isinstance(report.get(key), str) or not report[key].strip():
                missing.append(key)
        results.append({
            "id": name,
            "state": "ATTESTED_HEALTHY_NOT_INDEPENDENTLY_PROVEN" if not missing else "INJECTED_UNVERIFIED",
            "provider": report.get("provider") if isinstance(report.get("provider"), str) else None,
            "checked_at": report.get("checked_at") if isinstance(report.get("checked_at"), str) else None,
            "evidence_ref": report.get("evidence_ref") if isinstance(report.get("evidence_ref"), str) else None,
            "missing_attestations": sorted(set(missing)),
            "production_durable_claim_trusted": False,
        })
    return results


def _backup_status(runtime: Any) -> dict[str, Any]:
    if getattr(runtime, "runtime_dir", None) is None:
        return {"state": "NOT_AVAILABLE", "scheduler": None}
    scheduler = getattr(runtime, "backup_scheduler", None)
    if scheduler is None:
        return {"state": "ON_DEMAND_LOCAL_ONLY", "scheduler": None}
    try:
        status = scheduler.status()
    except Exception as exc:
        return {"state": "STATUS_UNAVAILABLE", "scheduler": None, "error_class": type(exc).__name__}
    if not isinstance(status, dict):
        return {"state": "STATUS_UNAVAILABLE", "scheduler": None}
    worker_running = status.get("worker_running") is True
    last_status = status.get("last_status")
    last_run_at = status.get("last_run_at")
    if not worker_running:
        state = "SCHEDULER_STOPPED"
    elif last_status in {"FAILED", "PARTIAL_OR_FAILED"}:
        state = "SCHEDULED_LOCAL_ONLY_DEGRADED"
    elif last_status == "SUCCESS" and last_run_at:
        state = "SCHEDULED_LOCAL_ONLY"
    else:
        state = "SCHEDULER_RUNNING_NO_CONFIRMED_BACKUP"
    scheduler_view = {
        **status,
        "last_backup_status": last_status,
        "last_backup_at": last_run_at,
        "worker_running": worker_running,
    }
    return {
        "state": state,
        "scheduler": scheduler_view,
        "last_backup_status": last_status,
        "last_backup_at": last_run_at,
        "worker_running": worker_running,
    }


_MODULE_STORAGE_BINDINGS = (
    ("ecosystem_state", "tenant_state", "tenant_state", None),
    ("provider_connections", "provider_connections", "tenant_state", None),
    ("tenant_decision_memory", "decision_memory", "tenant_state", None),
    ("timeframe_cycle_history", "timeframe_cycles", "tenant_state", None),
    ("assistant_conversations", "assistant_conversations", "assistant_conversations", None),
    ("news_evidence", "news_evidence", "news_evidence", "news_evidence_correlator"),
    ("oauth_state", "oauth_state", "ctrader_oauth_state", "tenant_ctrader_oauth_service"),
    ("oauth_tokens", "oauth_tokens", "ctrader_oauth_tokens", "tenant_ctrader_oauth_service"),
    ("tenant_notifications", "tenant_notification_outbox", "tenant_state", None),
    ("signal_evidence", "signal_evidence", "tenant_signal_evidence", None),
    ("market_snapshots", "market_snapshots", "tenant_signal_evidence", None),
    ("strategy_trials", "strategy_trials", "tenant_signal_evidence", None),
    ("operation_learning", "operation_learning", "tenant_signal_evidence", None),
    ("account_timeframe_monitor", "tenant_market_data", "tenant_market_data", "tenant_market_monitor"),
    ("market_timeframe_monitor", "market_timeframe", "market_timeframe_monitor", "market_monitor"),
    ("mt5_relay_tokens", "mt5_relay_tokens", "mt5_relay_tokens", None),
    ("tradingview_webhook_secrets", "tradingview_webhook_secrets", "tradingview_webhook_secrets", None),
    ("tradingview_alerts", "tradingview_alerts", "tenant_tradingview_alerts", None),
    ("economic_calendar", "economic_calendar", "economic_calendar", "economic_calendar_store"),
    # The visible fiscal reserve UI still uses its direct local FiscalReserve;
    # tenant_fiscal is a separate owner-sharded internal repository primitive.
    ("fiscal_reserve", "", "fiscal", None),
)


def _module_persistence_inventory(
    injected_by_id: dict[str, dict[str, Any]],
    stores: list[dict[str, Any]],
    runtime: Any | None = None,
) -> list[dict[str, Any]]:
    """Expose active persistence bindings without upgrading readiness or claiming durability."""
    local_by_id = {item.get("id"): item for item in stores}
    inventory = []
    for module_id, adapter_id, local_store_id, activation_attr in _MODULE_STORAGE_BINDINGS:
        if activation_attr is not None:
            if activation_attr == "news_evidence_correlator":
                active = getattr(
                    getattr(runtime, "ecosystem_service", None),
                    "news_evidence_correlator",
                    None,
                )
            else:
                active = getattr(runtime, activation_attr, None) if runtime is not None else None
            if active is None:
                inventory.append({
                    "module": module_id,
                    "backend": "NOT_ACTIVE",
                    "adapter_id": None,
                    "state": "NOT_ACTIVE",
                    "production_durable_claim_trusted": False,
                })
                continue
        adapter = injected_by_id.get(adapter_id) if adapter_id else None
        if adapter is not None:
            inventory.append({
                "module": module_id,
                "backend": "INJECTED_STORAGE_ADAPTER",
                "adapter_id": adapter_id,
                "state": adapter.get("state", "INJECTED_UNVERIFIED"),
                "production_durable_claim_trusted": False,
            })
            continue
        local = local_by_id.get(local_store_id)
        inventory.append({
            "module": module_id,
            "backend": "LOCAL_SQLITE" if local is not None else "NOT_AVAILABLE",
            "adapter_id": None,
            "state": local.get("state", "NOT_AVAILABLE") if local is not None else "NOT_AVAILABLE",
            "production_durable_claim_trusted": False,
        })
    return inventory


def _backup_worker_readiness_status(runtime: Any) -> dict[str, Any]:
    """Expose supervision proof separately from PostgreSQL and restore readiness."""
    adapter = getattr(runtime, "backup_worker_readiness_adapter", None)
    adapter_state = "NOT_CONFIGURED" if adapter is None else "PRESENT_NOT_INDEPENDENTLY_VERIFIED"
    supervision_verified = False
    evidence: dict[str, Any] = {}
    if isinstance(adapter, PostgresBackupSupervisorReadinessAdapter):
        try:
            report = adapter.readiness_report()
            if (
                isinstance(report, dict)
                and report.get("worker_supervised") is True
                and report.get("supervision_verified") is True
            ):
                supervision_verified = True
                adapter_state = "EXTERNAL_SUPERVISION_VERIFIED"
                evidence = {
                    "supervisor": report.get("supervisor"),
                    "service_unit": report.get("service_unit"),
                    "main_pid": report.get("main_pid"),
                    "restart_count": report.get("restart_count"),
                    "report_age_seconds": report.get("report_age_seconds"),
                }
            else:
                adapter_state = "EXTERNAL_SUPERVISION_EVIDENCE_REJECTED"
        except Exception as exc:
            adapter_state = "EXTERNAL_SUPERVISION_EVIDENCE_REJECTED"
            evidence = {"error_class": type(exc).__name__}

    blockers = ["BACKUP_RESTORE_EVIDENCE_NOT_VERIFIED_BY_RUNTIME"]
    if not supervision_verified:
        blockers.extend([
            "EXTERNAL_BACKUP_WORKER_READINESS_ADAPTER_NOT_INDEPENDENTLY_VERIFIED",
            "EXTERNAL_WORKER_SUPERVISION_NOT_PROVEN",
        ])
    return {
        "adapter": adapter_state,
        "process_liveness": (
            "VERIFIED_BY_EXTERNAL_SUPERVISOR_REPORT"
            if supervision_verified else "NOT_VERIFIED_BY_HTTP_RUNTIME"
        ),
        "worker_supervised": supervision_verified,
        "supervision_evidence": evidence,
        "database_connection": "NOT_VERIFIED",
        "persistence_ready": False,
        "backup_restore_proven": False,
        "backup_readiness": False,
        "production_claim_trusted": False,
        "blockers": blockers,
    }


def standalone_storage_status(runtime: Any) -> dict[str, Any]:
    """Report actual local SQLite presence/integrity without overstating production readiness."""
    runtime_dir = getattr(runtime, "runtime_dir", None)
    backup = _backup_status(runtime)
    if runtime_dir is None:
        return {
            "provider": "LOCAL_SQLITE",
            "required_stores": "NOT_AVAILABLE",
            "stores": [],
            "module_persistence": [],
            "tenant_isolation": "UNKNOWN",
            "multi_tenant_isolation": "NOT_IMPLEMENTED",
            "backup_restore": backup["state"],
            "backup_scheduler": backup["scheduler"],
            "backup_worker": _backup_worker_readiness_status(runtime),
            "production_storage": "NOT_PROVEN_BY_LOCAL_SQLITE_HEALTH",
            "deployment_topology": "UNKNOWN_NO_RUNTIME_DIRECTORY",
            "multi_replica_readiness": "BLOCKED_RUNTIME_NOT_AVAILABLE",
            "production_release_blockers": [
                "RUNTIME_STORAGE_NOT_AVAILABLE",
                "POSTGRESQL_OR_EQUIVALENT_SHARED_TRANSACTIONAL_DATABASE",
                "DISTRIBUTED_PROCESSING_AND_OUTBOX_LEASES",
                "DURABLE_SHARED_OAUTH_STORAGE_WITH_KMS",
                "EXTERNAL_NOTIFICATION_DELIVERY_PROVIDER",
                "TRUSTED_IDENTITY_PROVIDER_RUNTIME_VERIFICATION",
                "BACKUP_RESTORE_AND_RECOVERY_VALIDATION",
            ],
            "execution_authorized": False,
        }
    root = Path(runtime_dir)
    stores = []
    required_ready = True
    injected = _injected_adapter_status(runtime)
    injected_by_id = {item["id"]: item for item in injected}
    local_store_adapter = {
        "tenant_state": "tenant_state",
        "assistant_conversations": "assistant_conversations",
        "tenant_market_data": "tenant_market_data",
        "market_timeframe_monitor": "market_timeframe",
        "mt5_relay_tokens": "mt5_relay_tokens",
        "tradingview_webhook_secrets": "tradingview_webhook_secrets",
        "tenant_tradingview_alerts": "tradingview_alerts",
        "tenant_signal_evidence": "signal_evidence",
        "ctrader_oauth_state": "oauth_state",
        "ctrader_oauth_tokens": "oauth_tokens",
        "economic_calendar": "economic_calendar",
    }
    for store_id, filename, required, expected_schema in _DATABASES:
        path = root / filename
        adapter_id = local_store_adapter.get(store_id)
        adapter_status = injected_by_id.get(adapter_id) if adapter_id else None
        missing_schema: dict[str, list[str]] = {}
        if path.is_symlink():
            # A database path must remain inside the configured runtime directory.
            # Following a symlink here could make readiness inspect an unrelated file.
            state = "UNSAFE_PATH"
            detail = "SYMLINK_NOT_ALLOWED"
        elif adapter_status is not None:
            # The injected adapter is the active persistence path. A healthy
            # unused local SQLite file must not mask an unverified external store.
            state = adapter_status["state"]
            detail = adapter_status.get("reason")
        elif not path.is_file():
            state = "MISSING"
            detail = None
        else:
            try:
                detail, missing_schema = _integrity(path, expected_schema)
                if detail != "ok":
                    state = "INTEGRITY_ERROR"
                elif missing_schema:
                    state = "SCHEMA_INCOMPLETE"
                else:
                    state = "HEALTHY"
            except (OSError, sqlite3.Error) as exc:
                state = "UNREADABLE"
                detail = type(exc).__name__
        if required and state != "HEALTHY":
            required_ready = False
        if adapter_status is not None and adapter_status["state"] != "ATTESTED_HEALTHY_NOT_INDEPENDENTLY_PROVEN":
            required_ready = False
        stores.append({
            "id": store_id,
            "state": state,
            "required": required,
            "integrity": detail,
            "missing_schema": missing_schema,
        })
    if any(item["state"] != "ATTESTED_HEALTHY_NOT_INDEPENDENTLY_PROVEN" for item in injected):
        required_ready = False
    return {
        "provider": "LOCAL_SQLITE",
        "required_stores": "HEALTHY" if required_ready else "DEGRADED",
        "stores": stores,
        "module_persistence": _module_persistence_inventory(injected_by_id, stores, runtime),
        "injected_storage_adapters": injected,
        "external_storage_readiness": (
            "NONE_INJECTED" if not injected else
            "ATTESTED_WITHOUT_INDEPENDENT_PROOF" if all(
                item["state"] == "ATTESTED_HEALTHY_NOT_INDEPENDENTLY_PROVEN" for item in injected
            ) else "DEGRADED_UNVERIFIED"
        ),
        "tenant_isolation": "SINGLE_CONFIGURED_RUNTIME_IDENTITY",
        "multi_tenant_isolation": "NOT_IMPLEMENTED",
        "backup_restore": backup["state"],
        "backup_scheduler": backup["scheduler"],
        "backup_worker": _backup_worker_readiness_status(runtime),
        "production_storage": "NOT_PROVEN_BY_LOCAL_SQLITE_HEALTH",
        "deployment_topology": "SINGLE_HOST_ONLY",
        "multi_replica_readiness": "BLOCKED_SHARED_TRANSACTIONAL_DATABASE_REQUIRED",
        "production_release_blockers": [
            *(["INJECTED_STORAGE_HEALTH_ISOLATION_ATOMICITY_AND_BACKUP_RESTORE_NOT_VERIFIED"] if any(
                item["state"] != "ATTESTED_HEALTHY_NOT_INDEPENDENTLY_PROVEN" for item in injected
            ) else []),
            "POSTGRESQL_OR_EQUIVALENT_SHARED_TRANSACTIONAL_DATABASE",
            "DISTRIBUTED_PROCESSING_AND_OUTBOX_LEASES",
            "DURABLE_SHARED_OAUTH_STORAGE_WITH_KMS",
            "EXTERNAL_NOTIFICATION_DELIVERY_PROVIDER",
            "TRUSTED_IDENTITY_PROVIDER_RUNTIME_VERIFICATION",
            "BACKUP_RESTORE_AND_RECOVERY_VALIDATION",
        ],
        "execution_authorized": False,
    }
