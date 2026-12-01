from __future__ import annotations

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

from integration.tenant_connection_timeframe_monitor import TenantConnectionTimeframeMonitor
from integration.tenant_connection_timeframe_sqlite_postgres_migration import TenantConnectionTimeframeSQLitePostgresMigrator
from integration.postgres_tenant_connection_timeframe_storage import PostgresTenantConnectionTimeframeStorage
from security.tenant_context import TenantContext


class _Sessions:
    def get(self, context, connection_id):
        return None


@unittest.skipUnless(_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLTenantConnectionTimeframeMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_tf_migration_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self._drop_schema)

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(_DSN, options=f"-c search_path={self.schema}")

        self.factory = Factory()
        PostgresTenantConnectionTimeframeStorage(self.factory).initialize_schema()

    def _drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def _seed(self, path, owner, other):
        db = sqlite3.connect(path)
        db.execute(
            """INSERT INTO tenant_connection_timeframe_watch
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (owner.tenant_id, owner.subject_id, "a"*32, "EURUSD", "5m", 1, 1000.0,
             "2026-11-30T12:00:00+00:00", "BUY", "READY", None),
        )
        db.execute(
            """INSERT INTO tenant_connection_timeframe_watch
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (other.tenant_id, other.subject_id, "b"*32, "GBPUSD", "1m", 1, 1001.0,
             None, None, "WAITING", None),
        )
        db.execute(
            """INSERT INTO tenant_connection_timeframe_results
            VALUES (?,?,?,?,?,?,?,?)""",
            (owner.tenant_id, owner.subject_id, "a"*32, "EURUSD", "5m",
             "2026-11-30T12:00:00+00:00", '{"signal":"BUY"}', 1002.0),
        )
        db.execute(
            """INSERT INTO tenant_connection_notification_outbox
            (event_id,tenant_id,subject_id,connection_id,symbol,timeframe,candle_at,result_json,
             created_at,attempts,lease_until,lease_token,delivered_at,dead_at,last_error)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("event-0001", owner.tenant_id, owner.subject_id, "a"*32, "EURUSD", "5m",
             "2026-11-30T12:00:00+00:00", '{"signal":"BUY"}', 1003.0, 2,
             1100.0, "old-lease-token", None, None, None),
        )
        db.execute(
            "INSERT INTO tenant_connection_timeframe_processing_lease VALUES (?,?,?)",
            ("global-worker-lease", "old-worker", 1200.0),
        )
        db.commit()
        db.close()

    def test_owner_watches_results_and_outbox_migrate_idempotently_and_release_old_leases(self):
        owner = TenantContext("timeframe-tenant-a", "subject-a")
        other = TenantContext("timeframe-tenant-b", "subject-a")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "tenant-connection-timeframe-monitor.sqlite3")
            TenantConnectionTimeframeMonitor(path, _Sessions(), lambda _session, _context: None)
            self._seed(path, owner, other)
            migrator = TenantConnectionTimeframeSQLitePostgresMigrator(path, self.factory)
            snapshot = os.path.join(directory, "timeframe.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            self.assertTrue(manifest["inflight_outbox_leases_released"])
            first = migrator.import_snapshot(owner, snapshot, manifest)
            second = migrator.import_snapshot(owner, snapshot, manifest)
            self.assertEqual(first["tables"]["tenant_connection_timeframe_watch"]["inserted"], 1)
            self.assertEqual(first["tables"]["tenant_connection_timeframe_results"]["inserted"], 1)
            self.assertEqual(first["tables"]["tenant_connection_notification_outbox"]["inserted"], 1)
            self.assertEqual(second["tables"]["tenant_connection_notification_outbox"]["unchanged"], 1)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT lease_until,lease_token,attempts FROM controlador_tenant_connection_notification_outbox WHERE event_id=%s",
                        ("event-0001",),
                    )
                    self.assertEqual(cursor.fetchone(), (None, None, 2))
                    cursor.execute(
                        "SELECT count(*) FROM controlador_tenant_connection_timeframe_watch WHERE tenant_id=%s AND subject_id=%s",
                        (other.tenant_id, other.subject_id),
                    )
                    self.assertEqual(cursor.fetchone()[0], 0)
            with sqlite3.connect(path) as source:
                row = source.execute(
                    "SELECT lease_until,lease_token FROM tenant_connection_notification_outbox WHERE event_id=?",
                    ("event-0001",),
                ).fetchone()
                self.assertEqual(row, (1100.0, "old-lease-token"))

    def test_conflicting_outbox_rolls_back_watches_and_results(self):
        owner = TenantContext("timeframe-tenant-conflict", "subject-c")
        other = TenantContext("timeframe-other", "subject-c")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "tenant-connection-timeframe-monitor.sqlite3")
            TenantConnectionTimeframeMonitor(path, _Sessions(), lambda _session, _context: None)
            self._seed(path, owner, other)
            migrator = TenantConnectionTimeframeSQLitePostgresMigrator(path, self.factory)
            snapshot = os.path.join(directory, "timeframe.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO controlador_tenant_connection_notification_outbox
                        (event_id,tenant_id,subject_id,connection_id,symbol,timeframe,candle_at,
                         result_json,created_at,attempts)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        ("event-0001",owner.tenant_id,owner.subject_id,"a"*32,"EURUSD","5m",
                         "2026-11-30T12:00:00+00:00",'{"signal":"SELL"}',1003.0,2),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "timeframe conflict"):
                migrator.import_snapshot(owner, snapshot, manifest)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM controlador_tenant_connection_timeframe_watch WHERE tenant_id=%s AND subject_id=%s",
                        (owner.tenant_id,owner.subject_id),
                    )
                    self.assertEqual(cursor.fetchone()[0], 0)
