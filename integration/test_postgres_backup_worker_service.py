from __future__ import annotations

import json
from pathlib import Path

import pytest

from integration.postgres_backup_worker import PostgresBackupWorker
from integration.postgres_backup_worker_host import _validated_dependencies, _write_health, main
from integration.postgres_backup_worker_service import run_postgres_backup_worker_service


class StubWorker:
    def __init__(self, *, error=None):
        self.calls = 0
        self.error = error

    def run_once(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return {"status": "IDLE", "materialized_occurrences": 0}


def test_foreground_service_stops_cooperatively_and_never_claims_backup_readiness():
    worker = StubWorker()
    reports = []

    def stop_requested():
        return worker.calls >= 1

    result = run_postgres_backup_worker_service(
        worker,
        idle_interval_seconds=0.1,
        failure_backoff_max_seconds=1.0,
        health_reporter=reports.append,
        health_poll_interval_seconds=0.5,
        stop_requested=stop_requested,
    )

    assert worker.calls == 1
    assert result["state"] == "STOPPED"
    assert result["process_healthy"] is False
    assert result["backup_readiness"] is False
    assert any(report["process_healthy"] is True for report in reports)
    assert all(report["backup_readiness"] is False for report in reports)


def test_foreground_service_reports_cycle_exception_without_leaking_message():
    worker = StubWorker(error=RuntimeError("password=must-not-appear"))
    reports = []
    probes = {"count": 0}

    def stop_requested():
        probes["count"] += 1
        return probes["count"] > 1

    result = run_postgres_backup_worker_service(
        worker,
        idle_interval_seconds=0.1,
        failure_backoff_max_seconds=1.0,
        health_reporter=reports.append,
        stop_requested=stop_requested,
    )

    assert result["state"] == "STOPPED"
    assert result["consecutive_failures"] == 1
    assert result["last_error_type"] == "RuntimeError"
    degraded = [item for item in reports if item["state"] == "DEGRADED"]
    assert degraded
    assert degraded[-1]["process_healthy"] is True
    assert all("password" not in repr(report) for report in reports)


class WorkerConnectionFactory:
    shared_database = True
    backup_control_worker_allowed = True

    def __call__(self):
        raise AssertionError("host validation must not open a database connection")


class Completion:
    def verify_and_complete(self, **kwargs):
        raise AssertionError("host validation must not complete a backup")


def configured_worker():
    return PostgresBackupWorker(
        WorkerConnectionFactory(),
        lambda context, cancellation: "unused-manifest.json",
        Completion(),
    )


def test_host_factory_validation_requires_worker_instance_and_bounded_options():
    worker, options = _validated_dependencies({
        "worker": configured_worker(),
        "idle_interval_seconds": 2,
        "failure_backoff_max_seconds": 20,
    })
    assert isinstance(worker, PostgresBackupWorker)
    assert options == {
        "idle_interval_seconds": 2.0,
        "failure_backoff_max_seconds": 20.0,
    }


def test_host_factory_rejects_full_runtime_composition():
    import pytest

    with pytest.raises(RuntimeError, match="HTTP runtime"):
        _validated_dependencies({
            "worker": configured_worker(),
            "runtime": object(),
        })


def test_health_file_is_atomic_shape_and_explicitly_not_backup_readiness(tmp_path):
    path = tmp_path / "backup-worker-health.json"
    _write_health(path, {
        "state": "RUNNING",
        "process_healthy": True,
        "backup_readiness": True,
        "last_cycle_status": "IDLE",
        "last_cycle_age_seconds": 0.2,
        "cycle_in_progress": True,
        "cycle_started_at_unix": 123.0,
        "consecutive_failures": 0,
    })

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["state"] == "RUNNING"
    assert payload["process_healthy"] is True
    assert payload["backup_readiness"] is False
    assert payload["last_cycle_status"] == "IDLE"
    assert payload["cycle_in_progress"] is True
    assert payload["cycle_started_at_unix"] == 123.0
    assert not list(Path(tmp_path).glob("*.tmp"))

def test_foreground_service_rejects_unknown_worker_cycle_status():
    worker = StubWorker()
    worker.run_once = lambda: {"status": "SUCCESS_BUT_UNDEFINED"}
    probes = {"count": 0}

    def stop_requested():
        probes["count"] += 1
        return probes["count"] > 1

    result = run_postgres_backup_worker_service(
        worker,
        idle_interval_seconds=0.1,
        failure_backoff_max_seconds=1.0,
        stop_requested=stop_requested,
    )

    assert result["state"] == "STOPPED"
    assert result["consecutive_failures"] == 1
    assert result["last_error_type"] == "RuntimeError"
    assert result["last_cycle_status"] is None
    assert result["backup_readiness"] is False


def test_foreground_service_throttles_repeated_same_status_health_snapshots():
    worker = StubWorker()
    reports = []

    def stop_requested():
        return worker.calls >= 2

    result = run_postgres_backup_worker_service(
        worker,
        idle_interval_seconds=0.1,
        failure_backoff_max_seconds=1.0,
        health_reporter=reports.append,
        health_poll_interval_seconds=300.0,
        stop_requested=stop_requested,
    )

    running_reports = [item for item in reports if item["state"] == "RUNNING" and item["cycle_in_progress"] is False]
    assert worker.calls == 2
    assert len(running_reports) == 1
    assert result["state"] == "STOPPED"

def test_host_main_fails_closed_without_deployment_factory(tmp_path, monkeypatch):
    health_path = tmp_path / "backup-worker-health.json"
    monkeypatch.setenv("CONTROLADOR_POSTGRES_BACKUP_WORKER_HEALTH_FILE", str(health_path))
    monkeypatch.delenv("CONTROLADOR_POSTGRES_BACKUP_WORKER_HOST_FACTORY", raising=False)

    assert main() == 1
    payload = json.loads(health_path.read_text(encoding="utf-8"))
    assert payload["state"] == "FAILED"
    assert payload["process_healthy"] is False
    assert payload["backup_readiness"] is False
    assert payload["last_error_type"] == "RuntimeError"


def test_foreground_service_refreshes_health_during_long_backup_cycle():
    import threading

    entered = threading.Event()
    release = threading.Event()
    worker_calls = {"count": 0}
    reports = []

    class SlowWorker:
        def run_once(self):
            worker_calls["count"] += 1
            entered.set()
            assert release.wait(timeout=2.0)
            return {"status": "COMPLETED"}

    def release_after_heartbeat():
        assert entered.wait(timeout=1.0)
        # Allow multiple heartbeat intervals while run_once remains active.
        threading.Event().wait(0.7)
        release.set()

    releaser = threading.Thread(target=release_after_heartbeat, daemon=True)
    releaser.start()

    result = run_postgres_backup_worker_service(
        SlowWorker(),
        idle_interval_seconds=0.1,
        failure_backoff_max_seconds=1.0,
        health_reporter=reports.append,
        health_poll_interval_seconds=0.5,
        stop_requested=lambda: worker_calls["count"] >= 1,
    )
    releaser.join(timeout=1.0)

    during_cycle = [
        item for item in reports
        if item.get("cycle_in_progress") is True
    ]
    assert len(during_cycle) >= 2
    assert all(item["process_healthy"] is True for item in during_cycle)
    first_running = next(item for item in reports if item["state"] == "RUNNING")
    assert first_running["process_healthy"] is True
    assert all(item["backup_readiness"] is False for item in reports)
    assert result["cycle_in_progress"] is False
    assert result["state"] == "STOPPED"



@pytest.mark.parametrize("status", ["RETRY", "FAILED"])
def test_foreground_service_marks_returned_retry_and_failed_statuses_degraded(status):
    worker = StubWorker()
    worker.run_once = lambda: {"status": status}
    reports = []
    probes = {"count": 0}

    def stop_requested():
        probes["count"] += 1
        return probes["count"] > 1

    result = run_postgres_backup_worker_service(
        worker,
        idle_interval_seconds=0.1,
        failure_backoff_max_seconds=1.0,
        health_reporter=reports.append,
        stop_requested=stop_requested,
    )

    degraded = [item for item in reports if item["state"] == "DEGRADED"]
    assert degraded
    assert degraded[-1]["process_healthy"] is True
    assert degraded[-1]["last_cycle_status"] == status
    assert degraded[-1]["consecutive_failures"] == 1
    assert degraded[-1]["last_error_type"] == "BackupCycle" + status.title()
    assert result["backup_readiness"] is False



def test_foreground_service_reports_lost_lease_as_degraded_without_counting_pipeline_failure():
    worker = StubWorker()
    worker.run_once = lambda: {"status": "LEASE_LOST"}
    reports = []
    probes = {"count": 0}

    def stop_requested():
        probes["count"] += 1
        return probes["count"] > 1

    result = run_postgres_backup_worker_service(
        worker,
        idle_interval_seconds=0.1,
        failure_backoff_max_seconds=1.0,
        health_reporter=reports.append,
        stop_requested=stop_requested,
    )

    degraded = [item for item in reports if item["state"] == "DEGRADED"]
    assert degraded
    assert degraded[-1]["process_healthy"] is True
    assert degraded[-1]["last_cycle_status"] == "LEASE_LOST"
    assert degraded[-1]["consecutive_failures"] == 0
    assert degraded[-1]["last_error_type"] == "BackupLeaseLost"
    assert result["backup_readiness"] is False


def test_foreground_service_serializes_heartbeat_and_cycle_completion_reports():
    import threading
    import time

    release = threading.Event()
    worker_calls = {"count": 0}
    reports = []
    report_state = {"active": 0, "max_active": 0, "cycle_reports": 0}
    report_guard = threading.Lock()

    class CoordinatedWorker:
        def run_once(self):
            worker_calls["count"] += 1
            assert release.wait(timeout=2.0)
            return {"status": "COMPLETED"}

    def reporter(snapshot):
        with report_guard:
            report_state["active"] += 1
            report_state["max_active"] = max(
                report_state["max_active"], report_state["active"]
            )
            if snapshot.get("cycle_in_progress") is True:
                report_state["cycle_reports"] += 1
                if report_state["cycle_reports"] == 2:
                    release.set()
                    should_hold = True
                else:
                    should_hold = False
            else:
                should_hold = False
        if should_hold:
            # Keep the heartbeat publisher inside its callback while the main
            # worker loop completes and attempts to publish the post-cycle state.
            time.sleep(0.15)
        reports.append(dict(snapshot))
        with report_guard:
            report_state["active"] -= 1

    result = run_postgres_backup_worker_service(
        CoordinatedWorker(),
        idle_interval_seconds=0.1,
        failure_backoff_max_seconds=1.0,
        health_reporter=reporter,
        health_poll_interval_seconds=0.5,
        stop_requested=lambda: worker_calls["count"] >= 1,
    )

    assert worker_calls["count"] == 1
    assert report_state["max_active"] == 1
    assert any(
        item["last_cycle_status"] == "COMPLETED"
        and item["cycle_in_progress"] is False
        for item in reports
    )
    assert result["cycle_in_progress"] is False
    assert result["backup_readiness"] is False


def test_foreground_service_stops_if_cycle_health_heartbeat_cannot_join():
    import threading
    import time

    entered_heartbeat_report = threading.Event()
    release_heartbeat_report = threading.Event()
    worker_calls = {"count": 0}
    heartbeat_reports = {"count": 0}

    class FastWorker:
        def run_once(self):
            worker_calls["count"] += 1
            assert entered_heartbeat_report.wait(timeout=2.0)
            return {"status": "COMPLETED"}

    def reporter(snapshot):
        if snapshot.get("cycle_in_progress") is True:
            heartbeat_reports["count"] += 1
            # First in-progress report is emitted by the main thread before
            # the heartbeat thread starts. Block only the latter.
            if threading.current_thread().name == "postgres-backup-health-heartbeat":
                entered_heartbeat_report.set()
                release_heartbeat_report.wait(timeout=3.0)

    def release_after_timeout():
        assert entered_heartbeat_report.wait(timeout=2.0)
        # The service join timeout is 1 second at this poll interval.
        time.sleep(1.2)
        release_heartbeat_report.set()

    releaser = threading.Thread(target=release_after_timeout, daemon=True)
    releaser.start()
    result = run_postgres_backup_worker_service(
        FastWorker(),
        idle_interval_seconds=0.1,
        failure_backoff_max_seconds=1.0,
        health_reporter=reporter,
        health_poll_interval_seconds=0.5,
        stop_requested=lambda: worker_calls["count"] >= 1,
    )
    releaser.join(timeout=1.0)

    assert worker_calls["count"] == 1
    assert heartbeat_reports["count"] >= 2
    assert result["state"] == "STOPPED"
    assert result["cycle_in_progress"] is False
    assert result["consecutive_failures"] == 1
    assert result["last_error_type"] == "RuntimeError"
    assert result["backup_readiness"] is False


def test_health_writer_rejects_symlink_target_without_touching_referent(tmp_path):
    target = tmp_path / "trusted-target.json"
    target.write_text("keep-me", encoding="utf-8")
    link = tmp_path / "worker-health.json"
    link.symlink_to(target)

    with pytest.raises(RuntimeError, match="regular non-symlink"):
        _write_health(
            link,
            {"state": "RUNNING", "process_healthy": True},
        )

    assert target.read_text(encoding="utf-8") == "keep-me"
    assert link.is_symlink()


def test_health_writer_rejects_symlinked_parent_directory(tmp_path):
    real_directory = tmp_path / "real"
    real_directory.mkdir()
    linked_directory = tmp_path / "linked"
    linked_directory.symlink_to(real_directory, target_is_directory=True)

    with pytest.raises(OSError):
        _write_health(
            linked_directory / "worker-health.json",
            {"state": "RUNNING", "process_healthy": True},
        )

    assert not (real_directory / "worker-health.json").exists()
