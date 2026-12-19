from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from integration.standalone_foundation_status import standalone_storage_status


def _create_table(path, ddl):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(ddl)


def test_missing_tenant_market_data_database_degrades_storage_readiness(tmp_path):
    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))

    tenant_store = next(item for item in status["stores"] if item["id"] == "tenant_market_data")
    assert tenant_store["required"] is True
    assert tenant_store["state"] == "MISSING"
    assert status["required_stores"] == "DEGRADED"


def test_notification_outbox_readiness_requires_lease_fencing_column(tmp_path):
    path = tmp_path / "notification-outbox.sqlite3"
    _create_table(
        path,
        """
        CREATE TABLE notification_outbox (
            idempotency_key TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL,
            available_at REAL NOT NULL,
            lease_until REAL,
            created_at REAL NOT NULL,
            delivered_at REAL,
            last_error TEXT
        )
        """,
    )

    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))
    outbox = next(item for item in status["stores"] if item["id"] == "notification_outbox")

    assert outbox["state"] == "SCHEMA_INCOMPLETE"
    assert outbox["missing_schema"]["notification_outbox"] == ["lease_token"]
    assert status["required_stores"] == "DEGRADED"



def test_news_and_calendar_stores_are_visible_but_optional_in_readiness(tmp_path):
    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))

    news = next(item for item in status["stores"] if item["id"] == "news_evidence")
    calendar = next(item for item in status["stores"] if item["id"] == "economic_calendar")

    assert news["required"] is False
    assert news["state"] == "MISSING"
    assert calendar["required"] is False
    assert calendar["state"] == "MISSING"



def test_signal_evidence_store_is_visible_but_optional_in_readiness(tmp_path):
    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))

    evidence = next(
        item for item in status["stores"] if item["id"] == "tenant_signal_evidence"
    )

    assert evidence["required"] is False
    assert evidence["state"] == "MISSING"



def test_forecast_and_security_audit_stores_are_optional_readiness_entries(tmp_path):
    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))

    forecast = next(item for item in status["stores"] if item["id"] == "tenant_forecast_audit")
    security = next(item for item in status["stores"] if item["id"] == "security_audit")

    assert forecast["required"] is False
    assert forecast["state"] == "MISSING"
    assert security["required"] is False
    assert security["state"] == "MISSING"



def test_forecast_and_security_audit_schema_are_checked_when_present(tmp_path):
    from analysis.tenant_forecast_audit_store import TenantForecastAuditStore
    from security_audit import SecurityAudit

    TenantForecastAuditStore(tmp_path / "tenant-forecast-audit.sqlite3")
    SecurityAudit(database_path=str(tmp_path / "security-audit.sqlite3"))

    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))
    forecast = next(item for item in status["stores"] if item["id"] == "tenant_forecast_audit")
    security = next(item for item in status["stores"] if item["id"] == "security_audit")

    assert forecast["state"] == "HEALTHY"
    assert security["state"] == "HEALTHY"


def test_operation_learning_journal_schema_is_checked_in_shared_evidence_database(tmp_path):
    from analysis.tenant_market_snapshot_store import TenantMarketSnapshotStore
    from analysis.tenant_operation_learning_store import TenantOperationLearningStore
    from analysis.tenant_signal_evidence_store import TenantSignalEvidenceStore
    from analysis.tenant_strategy_trial_ledger import TenantStrategyTrialLedger

    database = tmp_path / "tenant-signal-evidence.sqlite3"
    TenantSignalEvidenceStore(database)
    TenantOperationLearningStore(database)
    TenantStrategyTrialLedger(database)
    # Match production runtime composition: this store creates the
    # append-only snapshot table and its required SQLite guards.
    TenantMarketSnapshotStore(database)
    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))
    evidence = next(item for item in status["stores"] if item["id"] == "tenant_signal_evidence")

    assert evidence["state"] == "HEALTHY"
    assert evidence["missing_schema"] == {}


def test_news_evidence_readiness_requires_append_only_triggers(tmp_path):
    path = tmp_path / "news-evidence.sqlite3"
    _create_table(
        path,
        """
        CREATE TABLE tenant_news_evidence (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            evidence_id TEXT NOT NULL,
            source_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            published_at TEXT,
            ingested_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY (tenant_id, subject_id, evidence_id),
            UNIQUE (tenant_id, subject_id, source_id, fingerprint)
        )
        """,
    )

    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))
    news = next(item for item in status["stores"] if item["id"] == "news_evidence")

    assert news["state"] == "SCHEMA_INCOMPLETE"
    assert news["missing_schema"]["tenant_news_evidence::<triggers>"] == [
        "trg_tenant_news_evidence_no_delete",
        "trg_tenant_news_evidence_no_update",
    ]


def test_calendar_readiness_requires_append_only_triggers(tmp_path):
    path = tmp_path / "economic-calendar.sqlite3"
    _create_table(
        path,
        """
        CREATE TABLE economic_calendar_observations (
            source_id TEXT NOT NULL,
            source_event_id TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            scheduled_at TEXT,
            scheduled_date TEXT,
            status TEXT NOT NULL,
            impact TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY (source_id, source_event_id, observed_at)
        )
        """,
    )

    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))
    calendar = next(item for item in status["stores"] if item["id"] == "economic_calendar")

    assert calendar["state"] == "SCHEMA_INCOMPLETE"
    assert calendar["missing_schema"]["economic_calendar_observations::<triggers>"] == [
        "trg_economic_calendar_no_delete",
        "trg_economic_calendar_no_update",
    ]


def test_signal_evidence_readiness_requires_append_only_triggers(tmp_path):
    path = tmp_path / "tenant-signal-evidence.sqlite3"
    _create_table(
        path,
        """
        CREATE TABLE tenant_signal_evidence (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            source_id TEXT NOT NULL,
            signal_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            direction TEXT NOT NULL,
            model_version TEXT NOT NULL,
            evidence_score REAL NOT NULL,
            score_semantics TEXT NOT NULL,
            candle_close_at TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            valid_until TEXT NOT NULL,
            provenance TEXT NOT NULL,
            PRIMARY KEY (tenant_id, subject_id, signal_id)
        )
        """,
    )

    status = standalone_storage_status(SimpleNamespace(runtime_dir=tmp_path))
    evidence = next(item for item in status["stores"] if item["id"] == "tenant_signal_evidence")

    assert evidence["state"] == "SCHEMA_INCOMPLETE"
    assert evidence["missing_schema"]["tenant_signal_evidence::<triggers>"] == [
        "trg_tenant_signal_evidence_no_delete",
        "trg_tenant_signal_evidence_no_update",
    ]


def test_module_persistence_inventory_reports_active_adapter_without_trusting_durability():
    from integration.standalone_foundation_status import _module_persistence_inventory

    injected = {
        "tenant_state": {
            "id": "tenant_state",
            "state": "INJECTED_UNVERIFIED",
            "production_durable_claim_trusted": False,
        },
        "provider_connections": {
            "id": "provider_connections",
            "state": "INJECTED_UNVERIFIED",
            "production_durable_claim_trusted": False,
        },
    }
    stores = [
        {"id": "tenant_state", "state": "HEALTHY"},
        {"id": "assistant_conversations", "state": "HEALTHY"},
    ]

    runtime = SimpleNamespace(
        tenant_ctrader_oauth_service=None,
        tenant_market_monitor=None,
        market_monitor=None,
        economic_calendar_store=None,
        tenant_fiscal_store_factory=object(),
        ecosystem_service=SimpleNamespace(news_evidence_correlator=None),
    )
    inventory = _module_persistence_inventory(injected, stores, runtime)
    by_module = {item["module"]: item for item in inventory}

    assert by_module["ecosystem_state"]["backend"] == "INJECTED_STORAGE_ADAPTER"
    assert by_module["ecosystem_state"]["state"] == "INJECTED_UNVERIFIED"
    assert by_module["provider_connections"]["backend"] == "INJECTED_STORAGE_ADAPTER"
    assert by_module["assistant_conversations"]["backend"] == "LOCAL_SQLITE"
    assert by_module["assistant_conversations"]["state"] == "HEALTHY"
    assert by_module["news_evidence"]["state"] == "NOT_ACTIVE"
    assert all(item["production_durable_claim_trusted"] is False for item in inventory)


def test_module_inventory_does_not_mark_inactive_optional_modules_as_connected():
    from integration.standalone_foundation_status import _module_persistence_inventory

    runtime = SimpleNamespace(
        tenant_ctrader_oauth_service=None,
        tenant_market_monitor=None,
        market_monitor=None,
        economic_calendar_store=None,
        tenant_fiscal_store_factory=object(),
        ecosystem_service=SimpleNamespace(news_evidence_correlator=None),
    )
    injected = {
        "oauth_state": {"id": "oauth_state", "state": "INJECTED_UNVERIFIED"},
        "oauth_tokens": {"id": "oauth_tokens", "state": "INJECTED_UNVERIFIED"},
        "news_evidence": {"id": "news_evidence", "state": "INJECTED_UNVERIFIED"},
    }

    inventory = _module_persistence_inventory(injected, [], runtime)
    by_module = {item["module"]: item for item in inventory}

    assert by_module["oauth_state"]["state"] == "NOT_ACTIVE"
    assert by_module["oauth_tokens"]["state"] == "NOT_ACTIVE"
    assert by_module["news_evidence"]["state"] == "NOT_ACTIVE"


def test_backup_worker_status_keeps_four_readiness_dimensions_separate(tmp_path):
    class SuccessfulLocalScheduler:
        worker_running = True

        def status(self):
            return {
                "worker_running": True,
                "last_status": "SUCCESS",
                "last_run_at": "2026-12-19T12:00:00Z",
            }

    runtime = SimpleNamespace(
        runtime_dir=tmp_path,
        backup_scheduler=SuccessfulLocalScheduler(),
    )
    status = standalone_storage_status(runtime)

    # A local SQLite backup success is not a signed PostgreSQL restore proof
    # and cannot attest an independently supervised remote worker.
    assert status["backup_restore"] == "SCHEDULED_LOCAL_ONLY"
    worker = status["backup_worker"]
    assert worker["adapter"] == "NOT_CONFIGURED"
    assert worker["process_liveness"] == "NOT_VERIFIED_BY_HTTP_RUNTIME"
    assert worker["worker_supervised"] is False
    assert worker["database_connection"] == "NOT_VERIFIED"
    assert worker["persistence_ready"] is False
    assert worker["backup_restore_proven"] is False
    assert worker["backup_readiness"] is False
    assert worker["production_claim_trusted"] is False


def test_backup_worker_status_does_not_trust_adapter_presence(tmp_path):
    runtime = SimpleNamespace(
        runtime_dir=tmp_path,
        backup_worker_readiness_adapter=object(),
    )
    status = standalone_storage_status(runtime)

    worker = status["backup_worker"]
    assert worker["adapter"] == "PRESENT_NOT_INDEPENDENTLY_VERIFIED"
    assert worker["worker_supervised"] is False
    assert worker["backup_restore_proven"] is False
    assert worker["backup_readiness"] is False


def test_backup_worker_status_is_explicit_when_runtime_is_unavailable():
    status = standalone_storage_status(SimpleNamespace(runtime_dir=None))

    assert status["backup_worker"]["adapter"] == "NOT_CONFIGURED"
    assert status["backup_worker"]["worker_supervised"] is False
    assert status["backup_worker"]["backup_readiness"] is False


def test_backup_worker_status_accepts_only_verified_supervisor_evidence(monkeypatch, tmp_path):
    from integration.postgres_backup_supervisor_readiness import (
        PostgresBackupSupervisorReadinessAdapter,
    )

    def verified_report(self):
        return {
            "worker_supervised": True,
            "supervision_verified": True,
            "supervisor": "systemd",
            "service_unit": "controlador-backup-worker.service",
            "main_pid": 4321,
            "restart_count": 1,
            "report_age_seconds": 2.0,
            "database_connection": "NOT_VERIFIED",
            "persistence_ready": False,
            "backup_restore_proven": False,
            "backup_readiness": False,
            "production_claim_trusted": False,
        }

    monkeypatch.setattr(PostgresBackupSupervisorReadinessAdapter, "readiness_report", verified_report)
    runtime = SimpleNamespace(
        runtime_dir=tmp_path,
        backup_worker_readiness_adapter=PostgresBackupSupervisorReadinessAdapter(
            report_file=tmp_path / "supervisor.json",
            expected_owner_uid=0,
            expected_unit="controlador-backup-worker.service",
        ),
    )

    worker = standalone_storage_status(runtime)["backup_worker"]

    assert worker["adapter"] == "EXTERNAL_SUPERVISION_VERIFIED"
    assert worker["process_liveness"] == "VERIFIED_BY_EXTERNAL_SUPERVISOR_REPORT"
    assert worker["worker_supervised"] is True
    assert worker["supervision_evidence"]["service_unit"] == "controlador-backup-worker.service"
    assert worker["database_connection"] == "NOT_VERIFIED"
    assert worker["persistence_ready"] is False
    assert worker["backup_restore_proven"] is False
    assert worker["backup_readiness"] is False
    assert worker["production_claim_trusted"] is False
    assert "EXTERNAL_WORKER_SUPERVISION_NOT_PROVEN" not in worker["blockers"]


def test_backup_worker_status_rejects_supervisor_report_without_verified_flags(monkeypatch, tmp_path):
    from integration.postgres_backup_supervisor_readiness import (
        PostgresBackupSupervisorReadinessAdapter,
    )

    monkeypatch.setattr(
        PostgresBackupSupervisorReadinessAdapter,
        "readiness_report",
        lambda self: {"worker_supervised": True, "supervision_verified": False},
    )
    runtime = SimpleNamespace(
        runtime_dir=tmp_path,
        backup_worker_readiness_adapter=PostgresBackupSupervisorReadinessAdapter(
            report_file=tmp_path / "supervisor.json",
            expected_owner_uid=0,
            expected_unit="controlador-backup-worker.service",
        ),
    )

    worker = standalone_storage_status(runtime)["backup_worker"]

    assert worker["adapter"] == "EXTERNAL_SUPERVISION_EVIDENCE_REJECTED"
    assert worker["worker_supervised"] is False
    assert worker["backup_readiness"] is False
