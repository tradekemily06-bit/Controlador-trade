from __future__ import annotations

import pytest

from integration.standalone_runtime import _select_provider_connection_storage
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_storage import TenantStorageBoundary


class StateOnlyStorage(TenantStorageBoundary):
    def get(self, context, key):
        return None

    def put(self, context, key, value):
        return None

    def delete(self, context, key):
        return None

    def append_unique_list_item(self, context, key, item, *, unique_field, limit):
        return True


def test_provider_connection_storage_defaults_to_sqlite(tmp_path):
    sqlite = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    assert _select_provider_connection_storage(sqlite) is sqlite


def test_provider_connection_storage_rejects_partial_atomic_contract():
    with pytest.raises(TypeError, match="TenantAtomicListStorage"):
        _select_provider_connection_storage(StateOnlyStorage())
