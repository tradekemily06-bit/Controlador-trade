from __future__ import annotations

import os
import tempfile
import unittest
from uuid import uuid4

_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None
    sql = None

from core.ecosystem_state_store import EcosystemStateStore
from core.ecosystem_state_sqlite_postgres_migration import EcosystemStateSQLitePostgresMigrator
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState


@unittest.skipUnless(_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLEcosystemStateMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_ecosystem_state_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self._drop_schema)

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(_DSN, options=f"-c search_path={self.schema}")

        self.factory = Factory()
        self.storage = PostgresTenantStorage(self.factory)
        self.storage.initialize_schema()

    def _drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def test_verified_single_user_state_imports_idempotently_to_one_owner(self):
        context = TenantContext("local-single-user", "legacy-owner")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ecosystem-state.sqlite3")
            source = EcosystemStateStore(path)
            source.save("preferences", {"theme": "dark", "notifications_enabled": True})
            with self.assertRaisesRegex(PermissionError, "explicitly confirmed"):
                EcosystemStateSQLitePostgresMigrator(path, self.factory, legacy_single_user_confirmed=True)
            source.save("notifications", [
                {"notification_id": "n-1", "kind": "SYSTEM", "title": "First"},
                {"notification_id": "n-2", "kind": "MARKET", "title": "Second"},
            ])
            migrator = EcosystemStateSQLitePostgresMigrator(path, self.factory, legacy_single_user_confirmed=True)
            snapshot = os.path.join(directory, "ecosystem-state.snapshot.json")
            manifest = migrator.export_snapshot(context, snapshot)
            self.assertEqual(manifest["keys"], ["ecosystem:notifications", "ecosystem:preferences"])
            first = migrator.import_snapshot(context, snapshot, manifest)
            second = migrator.import_snapshot(context, snapshot, manifest)
            self.assertEqual(first["inserted"], 2)
            self.assertEqual(second["inserted"], 0)
            self.assertEqual(second["unchanged"], 2)
            bound = TenantScopedEcosystemState(self.storage)
            self.assertEqual(bound.load_preferences(context), {"theme": "dark", "notifications_enabled": True})
            self.assertEqual([item["notification_id"] for item in bound.load_notifications(context)], ["n-1", "n-2"])
            other = TenantContext("different-tenant", "legacy-owner")
            self.assertIsNone(bound.load_preferences(other))
            self.assertEqual(bound.load_notifications(other), [])

    def test_conflicting_preference_rolls_back_notification_insert(self):
        context = TenantContext("local-single-user", "conflict-owner")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ecosystem-state.sqlite3")
            source = EcosystemStateStore(path)
            source.save("notifications", [{"notification_id": "n-1", "title": "Historical"}])
            source.save("preferences", {"theme": "dark"})
            migrator = EcosystemStateSQLitePostgresMigrator(path, self.factory, legacy_single_user_confirmed=True)
            snapshot = os.path.join(directory, "ecosystem-state.snapshot.json")
            manifest = migrator.export_snapshot(context, snapshot)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO controlador_tenant_state
                        (tenant_id,subject_id,key,value_json)
                        VALUES (%s,%s,%s,%s::jsonb)""",
                        (context.tenant_id, context.subject_id, "ecosystem:preferences", '{"theme":"light"}'),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "ecosystem state conflict"):
                migrator.import_snapshot(context, snapshot, manifest)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """SELECT count(*) FROM controlador_tenant_state
                        WHERE tenant_id=%s AND subject_id=%s AND key=%s""",
                        (context.tenant_id, context.subject_id, "ecosystem:notifications"),
                    )
                    self.assertEqual(cursor.fetchone()[0], 0)
