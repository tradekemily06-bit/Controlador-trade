from __future__ import annotations

import pytest

from integration.standalone_runtime import _select_tenant_decision_memory_storage
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_storage import TenantStorageBoundary
from security.tenant_scoped_decision_memory import TenantScopedDecisionMemory


class StateOnlyStorage(TenantStorageBoundary):
    def get(self, context, key):
        return None

    def put(self, context, key, value):
        return None

    def delete(self, context, key):
        return None


def test_decision_memory_storage_defaults_to_sqlite(tmp_path):
    sqlite = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    assert _select_tenant_decision_memory_storage(sqlite) is sqlite
    assert isinstance(TenantScopedDecisionMemory(sqlite), TenantScopedDecisionMemory)


def test_decision_memory_storage_rejects_missing_atomic_index_insert():
    with pytest.raises(TypeError, match="atomic indexed insert"):
        _select_tenant_decision_memory_storage(StateOnlyStorage())
