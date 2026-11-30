from __future__ import annotations

import os
import tempfile
import unittest
from uuid import uuid4

_POSTGRES_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None
    sql = None

from core.tenant_notification_outbox import TenantNotificationOutbox
from core.tenant_notification_outbox_sqlite_postgres_migration import TenantNotificationOutboxSQLitePostgresMigrator
from core.postgres_tenant_notification_outbox import PostgresTenantNotificationOutbox
from security.postgres_tenant_storage import PostgresTenantStorage
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext


@unittest.skipUnless(_POSTGRES_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLTenantNotificationOutboxMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_POSTGRES_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_outbox_migration_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self._drop_schema)

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(_POSTGRES_DSN, options=f"-c search_path={self.schema}")

        self.factory = Factory()
        PostgresTenantStorage(self.factory).initialize_schema()
        PostgresTenantNotificationOutbox(self.factory).initialize_schema()

    def _drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def test_owner_slice_import_is_idempotent_and_preserves_source(self):
        owner = TenantContext("notification-tenant-a", "subject-a")
        other = TenantContext("notification-tenant-b", "subject-a")
        with tempfile.TemporaryDirectory() as directory:
            sqlite_path = os.path.join(directory, "tenant-state.sqlite3")
            storage = SQLiteTenantStorage(sqlite_path)
            outbox = TenantNotificationOutbox(storage)
            self.assertTrue(outbox.publish(owner, {
                "notification_id": "notice-001", "kind": "SIGNAL",
                "title": "Signal ready", "body": "A signal is ready",
            }, now=1234.5))
            self.assertTrue(outbox.publish(owner, {
                "notification_id": "notice-002", "kind": "SYSTEM",
                "title": "System update", "body": "Update available",
            }, now=1235.5))
            self.assertTrue(outbox.publish(other, {
                "notification_id": "other-owner", "kind": "SYSTEM",
                "title": "Private", "body": "Other tenant",
            }, now=1236.5))
            migrator = TenantNotificationOutboxSQLitePostgresMigrator(sqlite_path, self.factory)
            snapshot = os.path.join(directory, "outbox.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            self.assertEqual(manifest["outbox_rows"], 2)
            first = migrator.import_snapshot(owner, snapshot, manifest)
            second = migrator.import_snapshot(owner, snapshot, manifest)
            self.assertEqual(first["outbox_inserted"], 2)
            self.assertEqual(second["outbox_inserted"], 0)
            self.assertEqual(second["outbox_unchanged"], 2)
            self.assertTrue(second["reconciliation_passed"])
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT notification_id FROM controlador_tenant_notification_outbox "
                        "WHERE tenant_id=%s AND subject_id=%s ORDER BY notification_id",
                        (other.tenant_id, other.subject_id),
                    )
                    self.assertEqual(cursor.fetchall(), [])
            self.assertTrue(os.path.isfile(sqlite_path))
            self.assertTrue(os.path.isfile(snapshot))

    def test_conflict_rolls_back_earlier_outbox_inserts(self):
        owner = TenantContext("notification-tenant-conflict", "subject")
        with tempfile.TemporaryDirectory() as directory:
            sqlite_path = os.path.join(directory, "tenant-state.sqlite3")
            outbox = TenantNotificationOutbox(SQLiteTenantStorage(sqlite_path))
            for notification_id in ("a-first", "z-conflict"):
                outbox.publish(owner, {
                    "notification_id": notification_id, "kind": "SYSTEM",
                    "title": notification_id, "body": "source payload",
                }, now=2000.0)
            migrator = TenantNotificationOutboxSQLitePostgresMigrator(sqlite_path, self.factory)
            snapshot = os.path.join(directory, "outbox.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO controlador_tenant_notification_outbox
                        (tenant_id,subject_id,notification_id,payload_json,status,attempts,
                         available_at,created_at)
                        VALUES (%s,%s,%s,%s::jsonb,'PENDING',0,2000,2000)""",
                        (owner.tenant_id, owner.subject_id, "z-conflict", '{"different":true}'),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "outbox conflict"):
                migrator.import_snapshot(owner, snapshot, manifest)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT notification_id FROM controlador_tenant_notification_outbox "
                        "WHERE tenant_id=%s AND subject_id=%s ORDER BY notification_id",
                        (owner.tenant_id, owner.subject_id),
                    )
                    self.assertEqual(cursor.fetchall(), [("z-conflict",)])
