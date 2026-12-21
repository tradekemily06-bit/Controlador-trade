from __future__ import annotations

import json

import pytest

from integration.postgres_backup_worker_healthcheck import (
    BackupWorkerHealthError,
    verify_backup_worker_health,
)


def _write_report(path, **overrides):
    report = {
        "schema": 1,
        "pid": 4321,
        "process_start_time_ticks": 987,
        "observed_at_unix": 1000.0,
        "state": "RUNNING",
        "process_healthy": True,
        "backup_readiness": False,
        "cycle_in_progress": False,
        "cycle_started_at_unix": None,
    }
    report.update(overrides)
    path.write_text(json.dumps(report), encoding="utf-8")


def test_health_probe_accepts_fresh_running_process_without_claiming_backup_readiness(tmp_path):
    path = tmp_path / "worker-health.json"
    _write_report(path)

    result = verify_backup_worker_health(
        path, now_unix=1010.0, process_probe=lambda pid: pid == 4321,
        process_start_time_probe=lambda _pid: 987,
    )

    assert result == {
        "healthy": True,
        "pid": 4321,
        "state": "RUNNING",
        "report_age_seconds": 10.0,
        "cycle_in_progress": False,
        "process_liveness": "VERIFIED",
        "worker_supervised": False,
        "database_connection": "NOT_VERIFIED",
        "persistence_ready": False,
        "backup_restore_proven": False,
        "supervision_verified": False,
        "backup_readiness": False,
    }


def test_health_probe_accepts_degraded_but_live_worker_without_claiming_backup_readiness(tmp_path):
    path = tmp_path / "worker-health.json"
    _write_report(path, state="DEGRADED")

    result = verify_backup_worker_health(
        path, now_unix=1010.0, process_probe=lambda _pid: True,
        process_start_time_probe=lambda _pid: 987,
    )

    assert result["healthy"] is True
    assert result["state"] == "DEGRADED"
    assert result["process_liveness"] == "VERIFIED"
    assert result["worker_supervised"] is False
    assert result["database_connection"] == "NOT_VERIFIED"
    assert result["persistence_ready"] is False
    assert result["backup_restore_proven"] is False
    assert result["supervision_verified"] is False
    assert result["backup_readiness"] is False


def test_health_probe_rejects_stale_report(tmp_path):
    path = tmp_path / "worker-health.json"
    _write_report(path)

    with pytest.raises(BackupWorkerHealthError, match="stale"):
        verify_backup_worker_health(
            path, now_unix=1040.0, max_report_age_seconds=30.0,
            process_probe=lambda _pid: True,
            process_start_time_probe=lambda _pid: 987,
        )


def test_health_probe_rejects_dead_process_even_when_report_is_fresh(tmp_path):
    path = tmp_path / "worker-health.json"
    _write_report(path)

    with pytest.raises(BackupWorkerHealthError, match="PID"):
        verify_backup_worker_health(
            path, now_unix=1010.0, process_probe=lambda _pid: False,
            process_start_time_probe=lambda _pid: 987,
        )


def test_health_probe_rejects_cycle_exceeding_configured_maximum(tmp_path):
    path = tmp_path / "worker-health.json"
    _write_report(
        path,
        cycle_in_progress=True,
        cycle_started_at_unix=100.0,
    )

    with pytest.raises(BackupWorkerHealthError, match="maximum allowed duration"):
        verify_backup_worker_health(
            path, now_unix=1000.0, max_cycle_duration_seconds=600.0,
            process_probe=lambda _pid: True,
            process_start_time_probe=lambda _pid: 987,
        )


def test_health_probe_rejects_any_claim_of_backup_readiness(tmp_path):
    path = tmp_path / "worker-health.json"
    _write_report(path, backup_readiness=True)

    with pytest.raises(BackupWorkerHealthError, match="must not self-assert"):
        verify_backup_worker_health(
            path, now_unix=1010.0, process_probe=lambda _pid: True
        )


def test_health_probe_rejects_symlinked_health_file(tmp_path):
    target = tmp_path / "real-health.json"
    link = tmp_path / "worker-health.json"
    _write_report(target)
    link.symlink_to(target)

    with pytest.raises(BackupWorkerHealthError, match="non-symlink"):
        verify_backup_worker_health(
            link, now_unix=1010.0, process_probe=lambda _pid: True
        )


def test_health_probe_accepts_exact_atomic_report_written_by_worker_host(tmp_path):
    from integration.postgres_backup_worker_host import _write_health
    import time

    health_file = tmp_path / "worker-health.json"
    now = time.time()
    _write_health(
        health_file,
        {
            "state": "RUNNING",
            "process_healthy": True,
            "backup_readiness": False,
            "last_cycle_status": "COMPLETED",
            "last_cycle_age_seconds": 4.0,
            "cycle_in_progress": True,
            "cycle_started_at_unix": now - 5.0,
            "consecutive_failures": 0,
            "last_error_type": None,
        },
    )

    result = verify_backup_worker_health(
        health_file,
        now_unix=now,
        process_probe=lambda pid: pid > 0,
        # _write_health reports this test process; the default /proc probe
        # independently checks its actual start identity.
    )

    assert result["healthy"] is True
    assert result["cycle_in_progress"] is True
    assert result["backup_readiness"] is False


def test_health_probe_rejects_oversized_health_report(tmp_path):
    path = tmp_path / "worker-health.json"
    path.write_bytes(b" " * (64 * 1024 + 1))

    with pytest.raises(BackupWorkerHealthError, match="size limit"):
        verify_backup_worker_health(
            path, now_unix=1010.0, process_probe=lambda _pid: True
        )

def test_health_probe_rejects_recycled_pid_even_when_pid_is_alive(tmp_path):
    path = tmp_path / "worker-health.json"
    _write_report(path, process_start_time_ticks=987)

    with pytest.raises(BackupWorkerHealthError, match="recycled"):
        verify_backup_worker_health(
            path,
            now_unix=1010.0,
            process_probe=lambda _pid: True,
            process_start_time_probe=lambda _pid: 654,
        )


def test_health_probe_rejects_missing_process_start_identity(tmp_path):
    path = tmp_path / "worker-health.json"
    _write_report(path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.pop("process_start_time_ticks")
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BackupWorkerHealthError, match="start identity"):
        verify_backup_worker_health(
            path,
            now_unix=1010.0,
            process_probe=lambda _pid: True,
            process_start_time_probe=lambda _pid: 987,
        )
