from __future__ import annotations

import pytest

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
