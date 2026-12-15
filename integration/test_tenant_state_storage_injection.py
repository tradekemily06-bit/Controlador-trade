from __future__ import annotations

import pytest

from integration.standalone_runtime import _select_tenant_state_storage
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState
from security.tenant_storage import TenantStorageBoundary


class NonAtomicTenantStorage(TenantStorageBoundary):
    production_durable = False

    def get(self, context, key):
        return None

    def put(self, context, key, value):
        return None

    def delete(self, context, key):
        return None

    def append_unique_list_item(self, context, key, item, *, unique_field, limit):
        return True


def test_runtime_storage_selection_defaults_to_existing_sqlite(tmp_path):
    sqlite = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    assert _select_tenant_state_storage(sqlite) is sqlite


def test_runtime_can_inject_only_the_ecosystem_state_storage(tmp_path):
    sqlite_for_other_repositories = object()
    injected = SQLiteTenantStorage(tmp_path / "injected-ecosystem-state.sqlite3")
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


def test_runtime_rejects_injected_storage_without_atomic_append(tmp_path):
    default = SQLiteTenantStorage(tmp_path / "default-tenant-state.sqlite3")
    with pytest.raises(TypeError, match="TenantAtomicListStorage"):
        _select_tenant_state_storage(default, NonAtomicTenantStorage())
