from __future__ import annotations

import json
import os

import pytest

from integration.postgres_backup_supervisor_healthcheck import (
    BackupSupervisorEvidenceError,
    verify_backup_supervisor_evidence,
)


def _report_file(tmp_path, **overrides):
    tmp_path.chmod(0o700)
    report = {
        "schema": 1,
        "manager": "systemd",
        "unit": "controlador-backup-worker.service",
        "active_state": "active",
        "sub_state": "running",
        "restart_policy": "on-failure",
        "restart_count": 1,
        "main_pid": 4321,
        "process_start_time_ticks": 98765,
        "observed_at_unix": 1000.0,
        "watchdog_active": True,
        "lease_monitor_active": True,
        "healthcheck_exit_code": 0,
    }
    report.update(overrides)
    path = tmp_path / "supervisor-report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    path.chmod(0o600)
    return path


def _verify(path, **kwargs):
    return verify_backup_supervisor_evidence(
        path,
        expected_owner_uid=os.getuid(),
        expected_unit="controlador-backup-worker.service",
        now_unix=1005.0,
        process_start_time_probe=lambda pid: 98765,
        **kwargs,
    )


def test_supervisor_evidence_requires_trusted_active_unit_and_process_identity(tmp_path):
    path = _report_file(tmp_path)

    result = _verify(path)

    assert result["worker_supervised"] is True
    assert result["supervision_verified"] is True
    assert result["service_unit"] == "controlador-backup-worker.service"
    assert result["database_connection"] == "NOT_VERIFIED"
    assert result["persistence_ready"] is False
    assert result["backup_restore_proven"] is False
    assert result["backup_readiness"] is False
    assert result["production_claim_trusted"] is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"unit": "unrelated.service"},
        {"active_state": "inactive"},
        {"sub_state": "failed"},
        {"restart_policy": "no"},
        {"restart_count": 7},
        {"watchdog_active": False},
        {"lease_monitor_active": False},
        {"healthcheck_exit_code": 1},
        {"observed_at_unix": 900.0},
    ],
)
def test_supervisor_evidence_fails_closed_on_invalid_operational_claims(tmp_path, overrides):
    path = _report_file(tmp_path, **overrides)

    with pytest.raises(BackupSupervisorEvidenceError):
        _verify(path)


def test_supervisor_evidence_rejects_recycled_pid(tmp_path):
    path = _report_file(tmp_path)

    with pytest.raises(BackupSupervisorEvidenceError, match="recycled"):
        verify_backup_supervisor_evidence(
            path,
            expected_owner_uid=os.getuid(),
            expected_unit="controlador-backup-worker.service",
            now_unix=1005.0,
            process_start_time_probe=lambda pid: 11111,
        )


def test_supervisor_evidence_rejects_group_or_world_writable_report(tmp_path):
    path = _report_file(tmp_path)
    path.chmod(0o666)

    with pytest.raises(BackupSupervisorEvidenceError, match="permissions"):
        _verify(path)


def test_supervisor_evidence_rejects_untrusted_parent_directory(tmp_path):
    path = _report_file(tmp_path)
    tmp_path.chmod(0o777)

    with pytest.raises(BackupSupervisorEvidenceError, match="directory ownership or permissions"):
        _verify(path)


def test_supervisor_evidence_rejects_symlink_report(tmp_path):
    path = _report_file(tmp_path)
    target = tmp_path / "target.json"
    path.rename(target)
    path.symlink_to(target.name)

    with pytest.raises(BackupSupervisorEvidenceError):
        _verify(path)


@pytest.mark.parametrize(
    "overrides",
    [
        {"schema": True},
        {"healthcheck_exit_code": False},
    ],
)
def test_supervisor_evidence_rejects_boolean_values_for_integer_attestations(tmp_path, overrides):
    path = _report_file(tmp_path, **overrides)

    with pytest.raises(BackupSupervisorEvidenceError):
        _verify(path)


def test_supervisor_evidence_rejects_symlink_in_ancestor_path_component(tmp_path):
    real_parent = tmp_path / "real" / "supervisor"
    real_parent.mkdir(parents=True)
    report_path = _report_file(real_parent)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "real", target_is_directory=True)
    redirected_path = alias / "supervisor" / report_path.name

    with pytest.raises(BackupSupervisorEvidenceError, match="symlink components"):
        _verify(redirected_path)


def test_supervisor_evidence_rejects_group_writable_ancestor_directory(tmp_path):
    parent = tmp_path / "deployment"
    parent.mkdir()
    nested = parent / "supervisor"
    nested.mkdir()
    path = _report_file(nested)
    parent.chmod(0o770)

    with pytest.raises(BackupSupervisorEvidenceError, match="ancestor permissions"):
        _verify(path)


def test_supervisor_evidence_rejects_fifo_report_without_blocking(tmp_path):
    tmp_path.chmod(0o700)
    fifo = tmp_path / "supervisor-report.json"
    os.mkfifo(fifo, 0o600)

    with pytest.raises(BackupSupervisorEvidenceError, match="regular non-symlink"):
        _verify(fifo)
