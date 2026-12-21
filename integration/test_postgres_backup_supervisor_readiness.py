from __future__ import annotations

import pytest

from integration.postgres_backup_supervisor_readiness import (
    PostgresBackupSupervisorReadinessAdapter,
)


def test_environment_factory_is_absent_when_no_supervisor_configuration(monkeypatch):
    for key in (
        "CONTROLADOR_BACKUP_SUPERVISOR_REPORT_FILE",
        "CONTROLADOR_BACKUP_SUPERVISOR_OWNER_UID",
        "CONTROLADOR_BACKUP_SUPERVISOR_SYSTEMD_UNIT",
    ):
        monkeypatch.delenv(key, raising=False)

    assert PostgresBackupSupervisorReadinessAdapter.from_environment() is None


def test_environment_factory_rejects_partial_configuration(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_REPORT_FILE", "/var/lib/controlador/supervisor.json")
    monkeypatch.delenv("CONTROLADOR_BACKUP_SUPERVISOR_OWNER_UID", raising=False)
    monkeypatch.delenv("CONTROLADOR_BACKUP_SUPERVISOR_SYSTEMD_UNIT", raising=False)

    with pytest.raises(ValueError, match="incomplete"):
        PostgresBackupSupervisorReadinessAdapter.from_environment()


def test_environment_factory_builds_read_only_adapter_from_complete_configuration(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_REPORT_FILE", "/var/lib/controlador/supervisor.json")
    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_OWNER_UID", "0")
    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_SYSTEMD_UNIT", "controlador-backup-worker.service")
    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_MAX_AGE_SECONDS", "20")
    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_MAX_RESTARTS", "4")

    adapter = PostgresBackupSupervisorReadinessAdapter.from_environment()

    assert adapter is not None
    assert str(adapter.report_file) == "/var/lib/controlador/supervisor.json"
    assert adapter.expected_owner_uid == 0
    assert adapter.expected_unit == "controlador-backup-worker.service"
    assert adapter.max_report_age_seconds == 20.0
    assert adapter.max_restarts == 4


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("CONTROLADOR_BACKUP_SUPERVISOR_OWNER_UID", "-1"),
        ("CONTROLADOR_BACKUP_SUPERVISOR_MAX_AGE_SECONDS", "0"),
        ("CONTROLADOR_BACKUP_SUPERVISOR_MAX_AGE_SECONDS", "nan"),
        ("CONTROLADOR_BACKUP_SUPERVISOR_MAX_RESTARTS", "-1"),
    ],
)
def test_environment_factory_rejects_invalid_supervisor_limits(monkeypatch, key, value):
    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_REPORT_FILE", "/var/lib/controlador/supervisor.json")
    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_OWNER_UID", "0")
    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_SYSTEMD_UNIT", "controlador-backup-worker.service")
    monkeypatch.setenv(key, value)

    with pytest.raises(ValueError):
        PostgresBackupSupervisorReadinessAdapter.from_environment()


def _signed_render_evidence(*, private_key=None, **overrides):
    import base64
    import json
    import time

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = private_key or Ed25519PrivateKey.generate()
    now = time.time()
    payload = {
        "schema": 1,
        "manager": "render",
        "service_id": "srv-controlador-backup",
        "service_type": "background_worker",
        "service_suspended": False,
        "deploy_id": "dep-controlador-live",
        "deploy_status": "live",
        "restart_count": 1,
        "restart_window_seconds": 3600,
        "observed_at_unix": now,
        "worker_health": {
            "state": "RUNNING",
            "process_healthy": True,
            "backup_readiness": False,
            "observed_at_unix": now,
        },
        "lease_monitor": {
            "active": True,
            "worker_progress_verified": True,
            "observed_at_unix": now,
            "last_lease_heartbeat_at_unix": now,
        },
    }
    payload.update(overrides)
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    envelope = {
        "signer_key_id": "render-supervisor-key-v1",
        "payload": payload,
        "signature": base64.b64encode(key.sign(canonical)).decode("ascii"),
    }
    return key, envelope


def test_render_supervisor_adapter_accepts_signed_platform_and_independent_lease_evidence():
    from cryptography.hazmat.primitives import serialization
    from integration.postgres_backup_supervisor_readiness import (
        RenderBackupSupervisorReadinessAdapter,
    )

    private_key, envelope = _signed_render_evidence()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    adapter = RenderBackupSupervisorReadinessAdapter(
        evidence_provider=lambda: envelope,
        expected_service_id="srv-controlador-backup",
        signer_key_id="render-supervisor-key-v1",
        public_key=public_key,
    )

    result = adapter.readiness_report()

    assert result["worker_supervised"] is True
    assert result["supervision_verified"] is True
    assert result["supervisor"] == "render"
    assert result["service_type"] == "background_worker"
    assert result["lease_monitor_active"] is True
    assert result["worker_progress_verified"] is True
    assert result["backup_readiness"] is False
    assert result["production_claim_trusted"] is False


def test_render_supervisor_adapter_rejects_tampered_or_wrong_service_evidence():
    from cryptography.hazmat.primitives import serialization
    from integration.postgres_backup_supervisor_readiness import (
        RenderBackupSupervisorEvidenceError,
        RenderBackupSupervisorReadinessAdapter,
    )

    private_key, envelope = _signed_render_evidence()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    envelope["payload"]["service_id"] = "srv-another-service"
    adapter = RenderBackupSupervisorReadinessAdapter(
        evidence_provider=lambda: envelope,
        expected_service_id="srv-controlador-backup",
        signer_key_id="render-supervisor-key-v1",
        public_key=public_key,
    )

    with pytest.raises(RenderBackupSupervisorEvidenceError, match="signature is invalid"):
        adapter.readiness_report()


def test_render_supervisor_adapter_fails_closed_without_independent_lease_monitor():
    from cryptography.hazmat.primitives import serialization
    from integration.postgres_backup_supervisor_readiness import (
        RenderBackupSupervisorEvidenceError,
        RenderBackupSupervisorReadinessAdapter,
    )

    private_key, envelope = _signed_render_evidence(
        lease_monitor={
            "active": False,
            "worker_progress_verified": False,
            "observed_at_unix": 0,
            "last_lease_heartbeat_at_unix": 0,
        }
    )
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    adapter = RenderBackupSupervisorReadinessAdapter(
        evidence_provider=lambda: envelope,
        expected_service_id="srv-controlador-backup",
        signer_key_id="render-supervisor-key-v1",
        public_key=public_key,
    )

    with pytest.raises(RenderBackupSupervisorEvidenceError, match="lease monitor is not active"):
        adapter.readiness_report()


def test_render_supervisor_adapter_requires_one_hour_restart_window():
    from cryptography.hazmat.primitives import serialization
    from integration.postgres_backup_supervisor_readiness import (
        RenderBackupSupervisorEvidenceError,
        RenderBackupSupervisorReadinessAdapter,
    )

    private_key, envelope = _signed_render_evidence(restart_window_seconds=300)
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    adapter = RenderBackupSupervisorReadinessAdapter(
        evidence_provider=lambda: envelope,
        expected_service_id="srv-controlador-backup",
        signer_key_id="render-supervisor-key-v1",
        public_key=public_key,
    )

    with pytest.raises(RenderBackupSupervisorEvidenceError, match="exact rolling one-hour"):
        adapter.readiness_report()


def test_render_supervisor_adapter_rejects_suspended_or_non_live_worker():
    from cryptography.hazmat.primitives import serialization
    from integration.postgres_backup_supervisor_readiness import (
        RenderBackupSupervisorEvidenceError,
        RenderBackupSupervisorReadinessAdapter,
    )

    for overrides, message in (
        ({"service_suspended": True}, "suspended"),
        ({"deploy_status": "update_in_progress"}, "no live deploy"),
        ({"service_type": "web_service"}, "not a background worker"),
    ):
        private_key, envelope = _signed_render_evidence(**overrides)
        public_key = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        adapter = RenderBackupSupervisorReadinessAdapter(
            evidence_provider=lambda envelope=envelope: envelope,
            expected_service_id="srv-controlador-backup",
            signer_key_id="render-supervisor-key-v1",
            public_key=public_key,
        )
        with pytest.raises(RenderBackupSupervisorEvidenceError, match=message):
            adapter.readiness_report()


def test_render_supervisor_environment_rejects_partial_or_mixed_modes(monkeypatch):
    from integration.postgres_backup_supervisor_readiness import (
        build_backup_supervisor_readiness_adapter_from_environment,
    )

    keys = (
        "CONTROLADOR_RENDER_BACKUP_WORKER_SERVICE_ID",
        "CONTROLADOR_RENDER_BACKUP_SUPERVISOR_KEY_ID",
        "CONTROLADOR_RENDER_BACKUP_SUPERVISOR_PUBLIC_KEY_B64",
        "CONTROLADOR_RENDER_BACKUP_SUPERVISOR_EVIDENCE_FACTORY",
        "CONTROLADOR_BACKUP_SUPERVISOR_REPORT_FILE",
        "CONTROLADOR_BACKUP_SUPERVISOR_OWNER_UID",
        "CONTROLADOR_BACKUP_SUPERVISOR_SYSTEMD_UNIT",
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CONTROLADOR_RENDER_BACKUP_WORKER_SERVICE_ID", "srv-controlador-backup")
    with pytest.raises(ValueError, match="incomplete"):
        build_backup_supervisor_readiness_adapter_from_environment()

    monkeypatch.setenv("CONTROLADOR_BACKUP_SUPERVISOR_REPORT_FILE", "/tmp/supervisor.json")
    with pytest.raises(ValueError, match="exactly one"):
        build_backup_supervisor_readiness_adapter_from_environment()


def test_render_supervisor_rejects_heartbeat_newer_than_monitor_snapshot():
    import time

    from cryptography.hazmat.primitives import serialization
    from integration.postgres_backup_supervisor_readiness import (
        RenderBackupSupervisorEvidenceError,
        RenderBackupSupervisorReadinessAdapter,
    )

    now = time.time()
    private_key, envelope = _signed_render_evidence(
        lease_monitor={
            "active": True,
            "worker_progress_verified": True,
            "observed_at_unix": now - 20.0,
            "last_lease_heartbeat_at_unix": now - 10.0,
        }
    )
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    adapter = RenderBackupSupervisorReadinessAdapter(
        evidence_provider=lambda: envelope,
        expected_service_id="srv-controlador-backup",
        signer_key_id="render-supervisor-key-v1",
        public_key=public_key,
    )

    with pytest.raises(RenderBackupSupervisorEvidenceError, match="newer than the independent lease-monitor"):
        adapter.readiness_report()
