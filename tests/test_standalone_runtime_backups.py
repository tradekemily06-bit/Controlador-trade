from __future__ import annotations

from integration.standalone_runtime import (
    StandaloneRuntime,
    _validate_backup_scheduler_mode,
)


def test_runtime_starts_opt_in_backup_scheduler_and_stops_it(tmp_path, monkeypatch):
    runtime_dir = tmp_path / "runtime"
    backup_dir = tmp_path / "backups"
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "runtime-test-owner")
    monkeypatch.setenv("CONTROLADOR_AUTOMATIC_BACKUP_ENABLED", "true")
    monkeypatch.setenv("CONTROLADOR_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("CONTROLADOR_BACKUP_INTERVAL_SECONDS", "3600")
    runtime = StandaloneRuntime(runtime_dir)
    try:
        assert runtime.backup_scheduler is not None
        assert len(runtime.backup_scheduler.additional_backup_services) == 1
        status = runtime.backup_scheduler.status()
        assert status["enabled"] is True
        assert status["worker_running"] is True
        assert status["interval_seconds"] == 3600
        assert status["last_run_at"] is None
    finally:
        runtime.close()
    assert runtime.backup_scheduler.status()["worker_running"] is False


def test_runtime_refuses_automatic_backup_without_external_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTROLADOR_SINGLE_USER_IDENTITY", "runtime-test-owner")
    monkeypatch.setenv("CONTROLADOR_AUTOMATIC_BACKUP_ENABLED", "true")
    monkeypatch.delenv("CONTROLADOR_BACKUP_DIR", raising=False)
    with __import__("pytest").raises(RuntimeError, match="CONTROLADOR_BACKUP_DIR"):
        StandaloneRuntime(tmp_path / "runtime")

def test_shared_storage_rejects_legacy_sqlite_backup_scheduler():
    import pytest

    with pytest.raises(RuntimeError, match="PostgreSQL backup worker must run as a separate"):
        _validate_backup_scheduler_mode(
            True,
            shared_storage_required=True,
            postgres_backup_worker_supervision={
                "worker_supervised": True,
                "supervision_verified": True,
                "backup_readiness": False,
                "production_claim_trusted": False,
            },
        )


def test_shared_storage_rejects_startup_without_external_worker_supervision():
    import pytest

    with pytest.raises(RuntimeError, match="requires independently verified PostgreSQL"):
        _validate_backup_scheduler_mode(False, shared_storage_required=True)


def test_shared_storage_accepts_separately_supervised_postgres_worker():
    report = {
        "worker_supervised": True,
        "supervision_verified": True,
        "backup_readiness": False,
        "production_claim_trusted": False,
    }

    assert _validate_backup_scheduler_mode(
        False,
        shared_storage_required=True,
        postgres_backup_worker_supervision=report,
    ) is None


def test_shared_storage_rejects_supervisor_claiming_backup_readiness():
    import pytest

    report = {
        "worker_supervised": True,
        "supervision_verified": True,
        "backup_readiness": True,
        "production_claim_trusted": True,
    }
    with pytest.raises(RuntimeError, match="must not be promoted"):
        _validate_backup_scheduler_mode(
            False,
            shared_storage_required=True,
            postgres_backup_worker_supervision=report,
        )


def test_backup_scheduler_mode_requires_boolean_flags():
    import pytest

    with pytest.raises(TypeError, match="must be booleans"):
        _validate_backup_scheduler_mode(1, shared_storage_required=True)


def test_local_runtime_keeps_existing_backup_scheduler_mode():
    assert _validate_backup_scheduler_mode(
        True,
        shared_storage_required=False,
    ) is None

def test_shared_storage_backup_gate_runs_after_storage_boundaries_and_before_side_effects(
    tmp_path, monkeypatch
):
    runtime_dir = tmp_path / "remote-runtime"
    monkeypatch.setenv("CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED", "true")
    monkeypatch.delenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", raising=False)
    monkeypatch.delenv("CONTROLADOR_AUTOMATIC_BACKUP_ENABLED", raising=False)

    # Isolate the backup gate: the real storage boundaries run earlier and
    # have their own tests asserting that they fail closed with specific errors.
    import integration.standalone_runtime as runtime_module
    import pytest

    monkeypatch.setattr(
        runtime_module, "validate_remote_legacy_store_boundary", lambda **kwargs: None
    )
    monkeypatch.setattr(
        runtime_module, "validate_multi_tenant_storage_gate", lambda **kwargs: None
    )

    with pytest.raises(
        RuntimeError,
        match="requires independently verified PostgreSQL",
    ):
        StandaloneRuntime(runtime_dir)

    assert not runtime_dir.exists()

def test_remote_backup_supervision_requires_valid_external_evidence():
    import pytest
    from integration.standalone_runtime import _verify_remote_backup_worker_supervision

    with pytest.raises(RuntimeError, match="externally supervised"):
        _verify_remote_backup_worker_supervision(None, required=True)

    class Invalid:
        def readiness_report(self):
            return {"worker_supervised": False, "supervision_verified": False}

    with pytest.raises(RuntimeError, match="not independently supervised"):
        _verify_remote_backup_worker_supervision(Invalid(), required=True)


def test_remote_backup_supervision_does_not_claim_durability():
    import pytest
    from integration.standalone_runtime import _verify_remote_backup_worker_supervision

    class Supervised:
        def readiness_report(self):
            return {
                "worker_supervised": True,
                "supervision_verified": True,
                "backup_readiness": False,
                "production_claim_trusted": False,
                "database_connection": "NOT_VERIFIED",
            }

    result = _verify_remote_backup_worker_supervision(Supervised(), required=True)
    assert result["supervision_verified"] is True
    assert result["backup_readiness"] is False
    assert result["production_claim_trusted"] is False

    class Overstated:
        def readiness_report(self):
            return {
                "worker_supervised": True,
                "supervision_verified": True,
                "backup_readiness": True,
                "production_claim_trusted": True,
            }

    with pytest.raises(RuntimeError, match="supervision-only"):
        _verify_remote_backup_worker_supervision(Overstated(), required=True)


def test_local_runtime_does_not_require_postgres_backup_supervisor():
    from integration.standalone_runtime import _verify_remote_backup_worker_supervision

    result = _verify_remote_backup_worker_supervision(None, required=False)
    assert result["status"] == "NOT_REQUIRED_LOCAL_RUNTIME"
    assert result["backup_readiness"] is False

