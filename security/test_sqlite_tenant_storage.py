from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from security.tenant_context import TenantContext
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_storage import TenantAtomicListStorage


class SQLiteTenantStorageTests(unittest.TestCase):
    def test_sqlite_implements_full_atomic_list_storage_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = SQLiteTenantStorage(Path(directory) / "tenant.sqlite3")
            self.assertIsInstance(storage, TenantAtomicListStorage)

    def test_atomic_unique_append_is_safe_across_storage_instances(self):
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "tenant-state.sqlite3"
            tenant = TenantContext("tenant-a", "user-a")

            def append(index: int) -> bool:
                storage = SQLiteTenantStorage(database)
                return storage.append_unique_list_item(
                    tenant, "events", {"event_id": f"event-{index}"},
                    unique_field="event_id", limit=200,
                )

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(append, range(40)))

            self.assertEqual(sum(results), 40)
            stored = SQLiteTenantStorage(database).get(tenant, "events")
            self.assertEqual(len(stored), 40)
            self.assertEqual({item["event_id"] for item in stored}, {
                f"event-{index}" for index in range(40)
            })

    def test_record_and_index_creation_is_atomic_across_storage_instances(self):
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "tenant-state.sqlite3"
            tenant = TenantContext("tenant-a", "user-a")

            def create(_: int) -> bool:
                storage = SQLiteTenantStorage(database)
                return storage.put_if_absent_with_index(
                    tenant, "records/record-1", {"record_id": "record-1"},
                    "records/index", {"record_id": "record-1"},
                    unique_field="record_id", limit=100,
                )

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(create, range(16)))

            self.assertEqual(sum(results), 1)
            storage = SQLiteTenantStorage(database)
            self.assertEqual(storage.get(tenant, "records/record-1"), {
                "record_id": "record-1"
            })
            self.assertEqual(storage.get(tenant, "records/index"), [
                {"record_id": "record-1"}
            ])

    def test_values_are_isolated_by_tenant_and_survive_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "tenant-state.sqlite3"
            tenant_a = TenantContext("tenant-a", "user-a")
            tenant_b = TenantContext("tenant-b", "user-b")

            first = SQLiteTenantStorage(database)
            first.put(tenant_a, "preferences", {"theme": "dark"})
            first.put(tenant_b, "preferences", {"theme": "light"})

            reopened = SQLiteTenantStorage(database)
            self.assertEqual(reopened.get(tenant_a, "preferences"), {"theme": "dark"})
            self.assertEqual(reopened.get(tenant_b, "preferences"), {"theme": "light"})

            reopened.delete(tenant_a, "preferences")
            self.assertIsNone(reopened.get(tenant_a, "preferences"))
            self.assertEqual(reopened.get(tenant_b, "preferences"), {"theme": "light"})

    def test_users_inside_same_tenant_are_isolated_by_subject(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "tenant-state.sqlite3"
            alice = TenantContext("tenant-a", "alice")
            bob = TenantContext("tenant-a", "bob")
            storage = SQLiteTenantStorage(database)
            storage.put(alice, "preferences", {"language": "pt-BR"})
            storage.put(bob, "preferences", {"language": "en"})
            self.assertEqual(storage.get(alice, "preferences"), {"language": "pt-BR"})
            self.assertEqual(storage.get(bob, "preferences"), {"language": "en"})
            storage.delete(alice, "preferences")
            self.assertIsNone(storage.get(alice, "preferences"))
            self.assertEqual(storage.get(bob, "preferences"), {"language": "en"})

    def test_legacy_unscoped_rows_are_preserved_but_not_reassigned(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "tenant-state.sqlite3"
            import sqlite3
            with sqlite3.connect(database) as connection:
                connection.execute(
                    "CREATE TABLE tenant_state (tenant_id TEXT NOT NULL, key TEXT NOT NULL, "
                    "value_json TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                    "PRIMARY KEY (tenant_id, key))"
                )
                connection.execute(
                    "INSERT INTO tenant_state(tenant_id, key, value_json) VALUES (?, ?, ?)",
                    ("tenant-a", "preferences", '{"language":"pt-BR"}'),
                )
            storage = SQLiteTenantStorage(database)
            self.assertIsNone(
                storage.get(TenantContext("tenant-a", "alice"), "preferences")
            )
            with sqlite3.connect(database) as connection:
                legacy = connection.execute(
                    "SELECT value_json FROM tenant_state_legacy_unscoped "
                    "WHERE tenant_id=? AND key=?",
                    ("tenant-a", "preferences"),
                ).fetchone()
            self.assertEqual(legacy[0], '{"language":"pt-BR"}')

    def test_missing_context_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = SQLiteTenantStorage(Path(directory) / "tenant.sqlite3")
            with self.assertRaises(PermissionError):
                storage.get(None, "preferences")  # type: ignore[arg-type]
            with self.assertRaises(PermissionError):
                storage.put(None, "preferences", {})  # type: ignore[arg-type]
            with self.assertRaises(PermissionError):
                storage.delete(None, "preferences")  # type: ignore[arg-type]

    def test_invalid_keys_and_non_json_values_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = SQLiteTenantStorage(Path(directory) / "tenant.sqlite3")
            tenant = TenantContext("tenant-a", "user-a")
            with self.assertRaises(ValueError):
                storage.get(tenant, " ")
            with self.assertRaises(ValueError):
                storage.get(tenant, "x" * 201)
            with self.assertRaises(ValueError):
                storage.put(tenant, "invalid", float("nan"))

    def test_local_sqlite_does_not_claim_production_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = SQLiteTenantStorage(Path(directory) / "tenant.sqlite3")
            self.assertFalse(storage.production_durable)
            self.assertFalse(storage.ready_for_production)


if __name__ == "__main__":
    unittest.main()
