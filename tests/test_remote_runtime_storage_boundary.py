from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from integration.standalone_runtime import (
    StandaloneRuntime,
    _validate_backup_scheduler_mode,
)

from integration.remote_runtime_storage_boundary import (
    REMOTE_LEGACY_STORE_BLOCKERS,
    validate_remote_legacy_store_boundary,
)


def test_local_simulation_keeps_existing_single_runtime_stores_available() -> None:
    validate_remote_legacy_store_boundary(required=False)


def test_remote_runtime_fails_closed_before_legacy_global_stores_are_rebound() -> None:
    with pytest.raises(RuntimeError, match="process-global stores") as error:
        validate_remote_legacy_store_boundary(required=True)

    for blocker in REMOTE_LEGACY_STORE_BLOCKERS:
        assert blocker in str(error.value)


def test_boundary_rejects_non_boolean_configuration() -> None:
    with pytest.raises(TypeError, match="required must be a boolean"):
        validate_remote_legacy_store_boundary(required=1)  # type: ignore[arg-type]


def test_remote_runtime_blocks_before_creating_runtime_directory(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "must-not-be-created"

    with patch.dict(
        os.environ,
        {"CONTROLADOR_REMOTE_ACCESS_REQUIRED": "1"},
        clear=True,
    ):
        with pytest.raises(RuntimeError, match="missing explicit tenant/owner storage adapters") as error:
            StandaloneRuntime(runtime_dir)

    assert "tenant_state_storage" in str(error.value)
    assert not runtime_dir.exists()


def test_multi_tenant_storage_mode_blocks_before_creating_runtime_directory(tmp_path: Path) -> None:
    runtime_dir = tmp_path / "multi-tenant-must-not-be-created"

    with patch.dict(
        os.environ,
        {"CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED": "1"},
        clear=True,
    ):
        with pytest.raises(RuntimeError, match="missing explicit tenant/owner storage adapters") as error:
            StandaloneRuntime(runtime_dir)

    assert "tenant_state_storage" in str(error.value)
    assert not runtime_dir.exists()


def test_legacy_global_learning_document_is_an_explicit_remote_blocker() -> None:
    assert "legacy_global_learning_state" in REMOTE_LEGACY_STORE_BLOCKERS
    with pytest.raises(RuntimeError, match="legacy_global_learning_state"):
        validate_remote_legacy_store_boundary(required=True)


def test_tenant_scoped_fiscal_preferences_and_notifications_are_not_global_blockers() -> None:
    # Fiscal API/area handlers use TenantFiscalStoreFactory and verified
    # request context. Preferences and notification inbox APIs use
    # TenantScopedEcosystemState with the verified TenantContext.
    assert "fiscal_reserve_and_pending_queues" not in REMOTE_LEGACY_STORE_BLOCKERS
    assert "ecosystem_preferences_and_notification_state" not in REMOTE_LEGACY_STORE_BLOCKERS

    # A direct boundary call without explicit disablement proof remains
    # fail-closed. StandaloneRuntime supplies the exact three-store attestation
    # only because its remote composition omits those legacy dependencies.
    with pytest.raises(RuntimeError, match="legacy_global_learning_state"):
        validate_remote_legacy_store_boundary(required=True)


def test_remote_boundary_passes_only_when_every_global_store_is_explicitly_disabled() -> None:
    validate_remote_legacy_store_boundary(
        required=True,
        disabled_stores=REMOTE_LEGACY_STORE_BLOCKERS,
    )


def test_remote_boundary_keeps_missing_global_stores_as_blockers() -> None:
    with pytest.raises(RuntimeError, match="legacy_decision_history"):
        validate_remote_legacy_store_boundary(
            required=True,
            disabled_stores=("legacy_global_learning_state",),
        )


def test_remote_boundary_rejects_unknown_or_duplicate_disabled_store_names() -> None:
    with pytest.raises(ValueError, match="unknown legacy store"):
        validate_remote_legacy_store_boundary(
            required=True, disabled_stores=("not-a-real-store",)
        )
    with pytest.raises(ValueError, match="cannot contain duplicates"):
        validate_remote_legacy_store_boundary(
            required=True,
            disabled_stores=("legacy_global_learning_state", "legacy_global_learning_state"),
        )


def test_shared_storage_never_falls_back_to_sqlite_backup_scheduler() -> None:
    # Remote deployments cannot use the in-process SQLite scheduler, even
    # when a separately supervised PostgreSQL backup worker exists.
    with pytest.raises(RuntimeError, match="PostgreSQL backup worker must run as a separate"):
        _validate_backup_scheduler_mode(True, shared_storage_required=True)

    # Disabling the local scheduler is necessary but not sufficient: startup
    # still requires independent evidence that the PostgreSQL worker is supervised.
    with pytest.raises(RuntimeError, match="requires independently verified PostgreSQL"):
        _validate_backup_scheduler_mode(False, shared_storage_required=True)
