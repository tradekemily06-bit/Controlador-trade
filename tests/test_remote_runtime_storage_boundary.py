from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from integration.standalone_runtime import StandaloneRuntime

from integration.remote_runtime_storage_boundary import (
    REMOTE_LEGACY_STORE_BLOCKERS,
    validate_remote_legacy_store_boundary,
)


def test_local_simulation_keeps_existing_single_runtime_stores_available() -> None:
    validate_remote_legacy_store_boundary(required=False)


def test_remote_runtime_fails_closed_before_legacy_global_stores_are_rebound() -> None:
    with pytest.raises(RuntimeError, match="remote runtime blocked") as error:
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
        with pytest.raises(RuntimeError, match="remote runtime blocked"):
            StandaloneRuntime(runtime_dir)

    assert not runtime_dir.exists()


def test_legacy_global_learning_document_is_an_explicit_remote_blocker() -> None:
    assert "legacy_global_learning_state" in REMOTE_LEGACY_STORE_BLOCKERS
    with pytest.raises(RuntimeError, match="legacy_global_learning_state"):
        validate_remote_legacy_store_boundary(required=True)


def test_tenant_fiscal_routes_do_not_depend_on_legacy_global_fiscal_stores() -> None:
    # The seven-area fiscal handler selects TenantFiscalStoreFactory using
    # verified_tenant_context; the WSGI fiscal API additionally requires the
    # shared-store durability and backup/restore attestation. The old
    # single-user repositories remain local compatibility only.
    assert "fiscal_reserve_and_pending_queues" not in REMOTE_LEGACY_STORE_BLOCKERS

    # This is not remote readiness: the other global stores still fail closed.
    with pytest.raises(RuntimeError, match="ecosystem_preferences_and_notification_state"):
        validate_remote_legacy_store_boundary(required=True)
