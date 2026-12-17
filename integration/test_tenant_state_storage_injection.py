from __future__ import annotations

import pytest

from integration.standalone_runtime import _select_tenant_state_storage
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState
from security.tenant_storage import TenantStorageBoundary


class InMemoryTenantStorage(TenantStorageBoundary):
    production_durable = False

    def __init__(self):
        self.values = {}

    def get(self, context, key):
        return self.values.get((context.tenant_id, context.subject_id, key))

    def put(self, context, key, value):
        self.values[(context.tenant_id, context.subject_id, key)] = value

    def delete(self, context, key):
        self.values.pop((context.tenant_id, context.subject_id, key), None)

    def append_unique_list_item(self, context, key, item, *, unique_field, limit):
        current = list(self.get(context, key) or [])
        if any(entry.get(unique_field) == item.get(unique_field) for entry in current):
            return False
        current.append(dict(item))
        self.put(context, key, current[-limit:])
        return True

    def append_idempotent_list_item(self, context, key, item, *, unique_field, limit):
        current = list(self.get(context, key) or [])
        for entry in current:
            if entry.get(unique_field) == item.get(unique_field):
                if entry != item:
                    raise ValueError("event_id already exists with different content")
                return False
        current.append(dict(item))
        self.put(context, key, current[-limit:])
        return True


def test_runtime_storage_selection_defaults_to_existing_sqlite(tmp_path):
    sqlite = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    assert _select_tenant_state_storage(sqlite) is sqlite


def test_shared_storage_mode_rejects_missing_tenant_state_storage():
    with pytest.raises(TypeError, match="SQLite fallback is forbidden"):
        _select_tenant_state_storage(None)


def test_runtime_can_inject_only_the_ecosystem_state_storage():
    sqlite_for_other_repositories = object()
    injected = InMemoryTenantStorage()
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


def test_runtime_rejects_injected_storage_without_atomic_append():
    with pytest.raises(TypeError, match="TenantStorageBoundary"):
        TenantScopedEcosystemState(object())
