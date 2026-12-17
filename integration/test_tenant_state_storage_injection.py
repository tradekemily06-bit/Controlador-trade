from __future__ import annotations

import pytest

from integration.standalone_runtime import (
    _build_legacy_notification_outbox,
    _select_tenant_state_storage,
)
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState
from security.tenant_storage import TenantStorageBoundary


class InMemoryTenantStorage(TenantStorageBoundary):
    production_durable = False

    def get(self, context, key):
        return None

    def put(self, context, key, value):
        pass

    def delete(self, context, key):
        pass


def test_runtime_storage_selection_defaults_to_existing_sqlite(tmp_path):
    sqlite = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    assert _select_tenant_state_storage(sqlite) is sqlite


def test_shared_storage_mode_does_not_create_legacy_sqlite_notification_outbox(tmp_path):
    runtime_dir = tmp_path / "remote-runtime"

    outbox = _build_legacy_notification_outbox(
        runtime_dir,
        shared_storage_required=True,
    )

    assert outbox is None
    assert not runtime_dir.exists()


def test_local_simulation_keeps_legacy_sqlite_notification_outbox(tmp_path):
    runtime_dir = tmp_path / "local-runtime"

    outbox = _build_legacy_notification_outbox(
        runtime_dir,
        shared_storage_required=False,
    )

    assert outbox is not None
    assert (runtime_dir / "notification-outbox.sqlite3").is_file()


def test_legacy_notification_outbox_storage_gate_requires_boolean(tmp_path):
    with pytest.raises(TypeError, match="shared_storage_required must be a boolean"):
        _build_legacy_notification_outbox(
            tmp_path / "invalid-runtime",
            shared_storage_required=1,
        )


def test_shared_storage_mode_rejects_missing_tenant_state_storage():
    with pytest.raises(TypeError, match="SQLite fallback is forbidden"):
        _select_tenant_state_storage(None)


def test_runtime_accepts_injected_storage_with_complete_atomic_contract(tmp_path):
    sqlite_for_other_repositories = object()
    injected = SQLiteTenantStorage(tmp_path / "injected-tenant-state.sqlite3")
    selected = _select_tenant_state_storage(sqlite_for_other_repositories, injected)
    assert selected is injected

    state = TenantScopedEcosystemState(selected)
    context = TenantContext("tenant-a", "subject-a")
    assert state.append_notification(
        context, {"notification_id": "evt-1", "title": "Teste"}
    )
    assert state.load_notifications(context) == [
        {"notification_id": "evt-1", "title": "Teste"}
    ]
    assert state.readiness()["production_ready"] is False


def test_runtime_rejects_injected_storage_without_atomic_batch_and_index_operations():
    with pytest.raises(TypeError, match="TenantAtomicListStorage"):
        _select_tenant_state_storage(None, InMemoryTenantStorage())
