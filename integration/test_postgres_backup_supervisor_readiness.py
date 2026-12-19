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
