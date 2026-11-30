from __future__ import annotations

import sqlite3

import pytest

from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_state_migration import (
    TenantStateSnapshotError,
    export_tenant_state_database,
    import_tenant_state_snapshot,
)


def test_tenant_state_export_is_deterministic_and_preserves_tenant_subject_scope(tmp_path) -> None:
    database = tmp_path / "tenant-state.sqlite3"
    storage = SQLiteTenantStorage(database)
    context_a = TenantContext("tenant-a", "subject-a")
    context_b = TenantContext("tenant-a", "subject-b")
    context_c = TenantContext("tenant-b", "subject-a")
    storage.put(context_a, "preferences", {"theme": "dark", "density": 2})
    storage.put(context_b, "preferences", {"theme": "light"})
    storage.put(context_c, "preferences", [{"watch": "EURUSD"}])
    storage.append_unique_list_item(
        context_a, "notifications", {"notification_id": "n1"},
        unique_field="notification_id", limit=50,
    )

    first = export_tenant_state_database(database)
    second = export_tenant_state_database(database)

    assert first["snapshot_sha256"] == second["snapshot_sha256"]
    assert first["row_count"] == 4
    assert first["tenant_subject_count"] == 3
    assert {
        (row["tenant_id"], row["subject_id"])
        for row in first["rows"]
    } == {
        ("tenant-a", "subject-a"),
        ("tenant-a", "subject-b"),
        ("tenant-b", "subject-a"),
    }
    assert any(row["value"] == {"theme": "dark", "density": 2} for row in first["rows"])


def test_tenant_state_export_refuses_legacy_unscoped_table(tmp_path) -> None:
    database = tmp_path / "tenant-state.sqlite3"
    SQLiteTenantStorage(database)
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE tenant_state_legacy_unscoped (key TEXT, value_json TEXT)")
    with pytest.raises(TenantStateSnapshotError, match="revisão manual"):
        export_tenant_state_database(database)


def test_tenant_state_export_refuses_invalid_json_and_symlink(tmp_path) -> None:
    database = tmp_path / "tenant-state.sqlite3"
    SQLiteTenantStorage(database)
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO tenant_state(tenant_id, subject_id, key, value_json) "
            "VALUES ('tenant-a', 'subject-a', 'bad', '{invalid')"
        )
    with pytest.raises(TenantStateSnapshotError, match="JSON inválido"):
        export_tenant_state_database(database)

    link = tmp_path / "tenant-state-link.sqlite3"
    link.symlink_to(database)
    with pytest.raises(TenantStateSnapshotError, match="link simbólico"):
        export_tenant_state_database(link)

def test_tenant_state_import_refuses_tampered_snapshot_before_connecting(tmp_path) -> None:
    database = tmp_path / "tenant-state.sqlite3"
    storage = SQLiteTenantStorage(database)
    storage.put(TenantContext("tenant-a", "subject-a"), "preferences", {"theme": "dark"})
    snapshot = export_tenant_state_database(database)
    snapshot["rows"][0]["value"] = {"theme": "tampered"}

    def must_not_connect():
        raise AssertionError("snapshot inválido não pode abrir destino PostgreSQL")

    must_not_connect.shared_database = True
    must_not_connect.production_durable = True
    with pytest.raises(TenantStateSnapshotError, match="hash global"):
        import_tenant_state_snapshot(snapshot, connection_factory=must_not_connect)
