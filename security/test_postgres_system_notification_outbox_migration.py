from __future__ import annotations

import json
import os
import sqlite3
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

from core.notification_outbox import PersistentNotificationOutbox
from core.notification_outbox_sqlite_postgres_migration import NotificationOutboxSQLitePostgresMigrator
from core.postgres_notification_outbox import PostgresPersistentNotificationOutbox
from security.postgres_tenant_storage import PostgresTenantStorage


@unittest.skipUnless(_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLSystemNotificationOutboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_system_outbox_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self._drop_schema)

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(_DSN, options=f"-c search_path={self.schema}")

        self.factory = Factory()
        PostgresTenantStorage(self.factory).initialize_schema()

    def _drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def _source(self, path):
        outbox = PersistentNotificationOutbox(path)
        for key in ("pending", "inflight", "delivered", "dead"):
            outbox.enqueue(key, {"kind": "SYSTEM", "event_id": key}, now=100.0)
        with sqlite3.connect(path) as db:
            db.execute("""UPDATE notification_outbox
                SET status='IN_FLIGHT',attempts=2,lease_until=9999,lease_token='old-lease'
                WHERE idempotency_key='inflight'""")
            db.execute("""UPDATE notification_outbox
                SET status='DELIVERED',attempts=1,delivered_at=150
                WHERE idempotency_key='delivered'""")
            db.execute("""UPDATE notification_outbox
                SET status='DEAD',attempts=8,last_error='TimeoutError'
                WHERE idempotency_key='dead'""")
        return outbox

    def test_global_queue_migrates_without_tenant_assignment_and_requeues_old_leases(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "notification-outbox.sqlite3")
            self._source(path)
            migrator = NotificationOutboxSQLitePostgresMigrator(path, self.factory)
            snapshot = os.path.join(directory, "system-outbox.snapshot.json")
            manifest = migrator.export_snapshot(snapshot)
            self.assertEqual(manifest["scope"], "SYSTEM_GLOBAL")
            self.assertEqual(manifest["row_count"], 4)
            self.assertEqual(manifest["inflight_requeued"], 1)
            first = migrator.import_snapshot(snapshot, manifest)
            second = migrator.import_snapshot(snapshot, manifest)
            self.assertEqual(first["inserted"], 4)
            self.assertEqual(second["inserted"], 0)
            self.assertEqual(second["unchanged"], 4)
            self.assertFalse(first["tenant_assignment"])
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT idempotency_key,status,attempts,lease_until,lease_token FROM controlador_system_notification_outbox ORDER BY idempotency_key"
                    )
                    rows = cursor.fetchall()
            state = {row[0]: row[1:] for row in rows}
            self.assertEqual(state["inflight"], ("PENDING", 2, None, None))
            self.assertEqual(state["delivered"], ("DELIVERED", 1, None, None))
            self.assertEqual(state["dead"], ("DEAD", 8, None, None))

    def test_postgres_outbox_claims_and_delivers_with_fenced_lease(self):
        outbox = PostgresPersistentNotificationOutbox(self.factory)
        self.assertTrue(outbox.enqueue("push-1", {"kind": "SYSTEM"}, now=10))
        self.assertFalse(outbox.enqueue("push-1", {"kind": "SYSTEM"}, now=11))
        claimed = outbox.claim_due(now=20, lease_seconds=30)
        self.assertEqual(len(claimed), 1)
        self.assertFalse(outbox.mark_delivered("push-1", "wrong-token", now=21))
        self.assertTrue(outbox.mark_delivered("push-1", claimed[0].lease_token, now=22))
        self.assertEqual(outbox.status_counts()["DELIVERED"], 1)

    def test_conflict_rolls_back_earlier_global_queue_inserts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "notification-outbox.sqlite3")
            self._source(path)
            migrator = NotificationOutboxSQLitePostgresMigrator(path, self.factory)
            snapshot = os.path.join(directory, "system-outbox.snapshot.json")
            manifest = migrator.export_snapshot(snapshot)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO controlador_system_notification_outbox
                        (idempotency_key,payload_json,status,attempts,available_at,created_at)
                        VALUES (%s,%s::jsonb,%s,%s,%s,%s)""",
                        ("pending", json.dumps({"kind":"SYSTEM","event_id":"wrong"}),
                         "DEAD", 8, 100.0, 100.0),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "system notification conflict"):
                migrator.import_snapshot(snapshot, manifest)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT count(*) FROM controlador_system_notification_outbox")
                    self.assertEqual(cursor.fetchone()[0], 1)
