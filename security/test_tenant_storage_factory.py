from __future__ import annotations

import pytest

from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_storage_factory import build_tenant_storage


class _ReadySharedStore:
    ready_for_production = True

    def append_unique_list_item(self, *args, **kwargs):
        raise NotImplementedError

    def put_if_absent_with_index(self, *args, **kwargs):
        raise NotImplementedError

    def upsert_unique_list_item(self, *args, **kwargs):
        raise NotImplementedError

    def update_list_item(self, *args, **kwargs):
        raise NotImplementedError

    def update_list_item_unique(self, *args, **kwargs):
        raise NotImplementedError


class _BasicOnlyStore:
    ready_for_production = True


def test_sqlite_backend_is_explicit_local_default(tmp_path):
    store = build_tenant_storage("sqlite", tmp_path / "tenant.sqlite3")
    assert isinstance(store, SQLiteTenantStorage)
    assert store.path == tmp_path / "tenant.sqlite3"


def test_postgresql_backend_returns_only_ready_shared_adapter(tmp_path):
    shared = _ReadySharedStore()
    assert build_tenant_storage(
        "postgresql", tmp_path / "must-not-exist.sqlite3", shared_adapter=shared
    ) is shared
    assert not (tmp_path / "must-not-exist.sqlite3").exists()


def test_postgresql_backend_never_falls_back_when_adapter_missing(tmp_path):
    with pytest.raises(RuntimeError, match="requires a host-configured shared adapter"):
        build_tenant_storage("postgresql", tmp_path / "fallback.sqlite3")
    assert not (tmp_path / "fallback.sqlite3").exists()


def test_postgresql_backend_rejects_adapter_without_atomic_contract(tmp_path):
    with pytest.raises(RuntimeError, match="every atomic list operation"):
        build_tenant_storage(
            "postgresql", tmp_path / "fallback.sqlite3", shared_adapter=_BasicOnlyStore()
        )
    assert not (tmp_path / "fallback.sqlite3").exists()


def test_postgresql_backend_rejects_adapter_not_ready(tmp_path):
    shared = _ReadySharedStore()
    shared.ready_for_production = False
    with pytest.raises(RuntimeError, match="SQLite fallback is prohibited"):
        build_tenant_storage(
            "postgresql", tmp_path / "fallback.sqlite3", shared_adapter=shared
        )
    assert not (tmp_path / "fallback.sqlite3").exists()


def test_unknown_backend_is_rejected_without_creating_sqlite(tmp_path):
    with pytest.raises(RuntimeError, match="must be sqlite or postgresql"):
        build_tenant_storage("auto", tmp_path / "fallback.sqlite3")
    assert not (tmp_path / "fallback.sqlite3").exists()


def test_shared_adapter_cannot_be_silently_ignored_in_sqlite_mode(tmp_path):
    with pytest.raises(RuntimeError, match="only valid with postgresql"):
        build_tenant_storage(
            "sqlite", tmp_path / "local.sqlite3", shared_adapter=_ReadySharedStore()
        )
