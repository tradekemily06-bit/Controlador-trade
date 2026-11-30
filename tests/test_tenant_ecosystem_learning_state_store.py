from __future__ import annotations

import pytest

from core.learning_state_store import LearningStateStore
from core.tenant_ecosystem_learning_state_store import TenantEcosystemLearningStateStore
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext


def test_learning_state_backend_isolated_by_tenant_and_subject(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    owner_a = TenantContext("tenant-a", "subject-a")
    owner_b = TenantContext("tenant-b", "subject-a")
    owner_a_other_subject = TenantContext("tenant-a", "subject-b")

    first = TenantEcosystemLearningStateStore(storage, owner_a)
    first.save("learning_state", {"schema_version": 1, "resources": {"r1": {}}})

    assert first.load("learning_state") == {
        "schema_version": 1,
        "resources": {"r1": {}},
    }
    assert TenantEcosystemLearningStateStore(storage, owner_b).load("learning_state") is None
    assert (
        TenantEcosystemLearningStateStore(storage, owner_a_other_subject).load("learning_state")
        is None
    )


def test_learning_state_schema_validation_remains_in_domain_store(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    context = TenantContext("tenant-a", "subject-a")
    backend = TenantEcosystemLearningStateStore(storage, context)
    backend.save("learning_state", {"schema_version": 999})

    with pytest.raises(ValueError, match="unsupported or invalid learning state schema"):
        LearningStateStore(backend).load()


def test_learning_state_backend_rejects_invalid_keys_and_missing_context(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    with pytest.raises(PermissionError):
        TenantEcosystemLearningStateStore(storage, None)  # type: ignore[arg-type]

    backend = TenantEcosystemLearningStateStore(
        storage, TenantContext("tenant-a", "subject-a")
    )
    with pytest.raises(ValueError):
        backend.load(" ")


def test_learning_state_backend_survives_storage_reopen(tmp_path):
    path = tmp_path / "tenant-state.sqlite3"
    owner = TenantContext("tenant-a", "subject-a")
    TenantEcosystemLearningStateStore(
        SQLiteTenantStorage(path), owner
    ).save("learning_state", {"schema_version": 1, "sources": {}})

    restored = TenantEcosystemLearningStateStore(SQLiteTenantStorage(path), owner)
    assert restored.load("learning_state") == {
        "schema_version": 1,
        "sources": {},
    }
