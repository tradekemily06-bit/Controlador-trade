from __future__ import annotations

import os
import tempfile
import unittest
from uuid import uuid4

_POSTGRES_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:  # pragma: no cover
    psycopg = None
    sql = None

from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from core.tenant_state_sqlite_postgres_migration import (
    TenantStateSQLitePostgresMigrator,
)


@unittest.skipUnless(_POSTGRES_DSN and psycopg is not None,
                     "requires CONTROLADOR_TEST_POSTGRES_DSN and psycopg v3")
class TenantStateSQLitePostgresMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_POSTGRES_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_tenant_state_migration_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self._drop_schema)
        self.temp = tempfile.TemporaryDirectory(prefix="controlador-tenant-state-")
        self.addCleanup(self.temp.cleanup)
        runtime = os.path.join(self.temp.name, "runtime")
        os.makedirs(runtime)
        self.sqlite = SQLiteTenantStorage(os.path.join(runtime, "tenant-state.sqlite3"))

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(
                    _POSTGRES_DSN,
                    options=f"-c search_path={self.schema}",
                )

        self.factory = Factory()
        self.postgres = PostgresTenantStorage(self.factory)
        self.postgres.initialize_schema()
        self.migrator = TenantStateSQLitePostgresMigrator(
            self.sqlite, self.postgres
        )

    def _drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                sql.Identifier(self.schema)
            ))

    def test_owner_slice_exports_imports_idempotently_and_preserves_source(self):
        owner = TenantContext("tenant-state-migration", "subject-a")
        other = TenantContext("tenant-state-migration", "subject-b")
        self.sqlite.put(owner, "ecosystem:preferences", {"theme": "dark", "timeframe": "5m"})
        self.sqlite.put(owner, "analysis:decision-index", [
            {"decision_id": "decision-001"}
        ])
        self.sqlite.put(other, "private:other-subject", {"must_not_move": True})

        directory = os.path.join(self.temp.name, "exports")
        os.makedirs(directory)
        snapshot = os.path.join(directory, "tenant-state.sqlite3")
        exported = self.migrator.export_snapshot(owner, snapshot)
        self.assertEqual(exported["status"], "EXPORTED")
        self.assertEqual(exported["details"]["row_count"], 2)
        self.assertTrue(os.path.isfile(snapshot))
        self.assertTrue(os.path.isfile(exported["manifest"]))

        first = self.migrator.import_snapshot(
            owner, snapshot, exported["manifest"]
        )
        self.assertEqual(first["status"], "IMPORTED")
        self.assertEqual(first["inserted"], 2)
        self.assertEqual(first["unchanged"], 0)
        self.assertTrue(first["reconciliation_passed"])
        self.assertEqual(
            self.postgres.get(owner, "ecosystem:preferences"),
            {"theme": "dark", "timeframe": "5m"},
        )
        self.assertIsNone(self.postgres.get(other, "private:other-subject"))

        second = self.migrator.import_snapshot(
            owner, snapshot, exported["manifest"]
        )
        self.assertEqual(second["inserted"], 0)
        self.assertEqual(second["unchanged"], 2)
        self.assertTrue(second["idempotent"])
        self.assertEqual(
            self.sqlite.get(owner, "ecosystem:preferences"),
            {"theme": "dark", "timeframe": "5m"},
        )

    def test_conflicting_key_rolls_back_earlier_inserts(self):
        owner = TenantContext("tenant-state-conflict", "subject")
        self.sqlite.put(owner, "a-first", {"value": "source"})
        self.sqlite.put(owner, "z-conflict", {"value": "source-conflict"})

        directory = os.path.join(self.temp.name, "exports")
        os.makedirs(directory)
        snapshot = os.path.join(directory, "tenant-state.sqlite3")
        exported = self.migrator.export_snapshot(owner, snapshot)
        self.postgres.put(owner, "z-conflict", {"value": "different-target"})

        with self.assertRaisesRegex(RuntimeError, "conflicting tenant state key"):
            self.migrator.import_snapshot(owner, snapshot, exported["manifest"])

        self.assertIsNone(self.postgres.get(owner, "a-first"))
        self.assertEqual(
            self.postgres.get(owner, "z-conflict"),
            {"value": "different-target"},
        )


if __name__ == "__main__":
    unittest.main()
