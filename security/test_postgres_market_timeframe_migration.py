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

from integration.market_timeframe_monitor import MarketTimeframeMonitor
from integration.market_timeframe_sqlite_postgres_migration import MarketTimeframeSQLitePostgresMigrator
from integration.postgres_tenant_connection_timeframe_storage import PostgresTenantConnectionTimeframeStorage
from security.tenant_context import TenantContext


class _Analyzer:
    def analyze(self, **kwargs):
        return {}


@unittest.skipUnless(_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLMarketTimeframeMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_market_timeframe_migration_" + uuid4().hex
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

    def _source(self, path, owner, other):
        with sqlite3.connect(path) as db:
            db.execute(
                """CREATE TABLE market_timeframe_watch (
                    symbol TEXT NOT NULL,timeframe TEXT NOT NULL,enabled INTEGER NOT NULL,
                    created_at REAL NOT NULL,last_processed_candle TEXT,last_signal TEXT,
                    last_status TEXT NOT NULL,last_error TEXT,PRIMARY KEY(symbol,timeframe)
                )"""
            )
            db.execute(
                """CREATE TABLE market_timeframe_results (
                    symbol TEXT NOT NULL,timeframe TEXT NOT NULL,candle_at TEXT NOT NULL,
                    result_json TEXT NOT NULL,recorded_at REAL NOT NULL,
                    PRIMARY KEY(symbol,timeframe,candle_at)
                )"""
            )
            db.execute(
                "INSERT INTO market_timeframe_watch VALUES (?,?,?,?,?,?,?,?)",
                ("AUDUSD","1m",1,99.0,None,None,"READY",None),
            )
            db.execute(
                "INSERT INTO market_timeframe_results VALUES (?,?,?,?,?)",
                ("AUDUSD","1m","2026-11-30T11:00:00+00:00",'{"signal":"WAIT"}',99.5),
            )
        # The trusted default context maps pre-tenant legacy rows into v2.
        MarketTimeframeMonitor(path, _Analyzer(), default_context=owner)
        with sqlite3.connect(path) as db:
            db.execute(
                """INSERT INTO market_timeframe_watch_v2
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (owner.tenant_id, owner.subject_id, "EURUSD", "5m", 1, 100.0,
                 "2026-11-30T12:00:00+00:00", "AGUARDAR", "READY", None),
            )
            db.execute(
                """INSERT INTO market_timeframe_watch_v2
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (other.tenant_id, other.subject_id, "GBPUSD", "1m", 1, 101.0,
                 None, None, "WAITING", None),
            )
            db.execute(
                """INSERT INTO market_timeframe_results_v2
                VALUES (?,?,?,?,?,?,?)""",
                (owner.tenant_id, owner.subject_id, "EURUSD", "5m",
                 "2026-11-30T12:00:00+00:00", json.dumps({"signal":"AGUARDAR"}), 102.0),
            )
            db.execute(
                "INSERT INTO market_timeframe_processing_lease VALUES (?,?,?)",
                ("active-worker", "old-token", 9999999999.0),
            )

    def test_owner_history_imports_idempotently_and_omits_ephemeral_leases(self):
        owner = TenantContext("generic-market-a", "subject-a")
        other = TenantContext("generic-market-b", "subject-a")
        with tempfile.TemporaryDirectory() as directory:
            source_path = os.path.join(directory, "market-timeframe-monitor.sqlite3")
            self._source(source_path, owner, other)
            migrator = MarketTimeframeSQLitePostgresMigrator(source_path, self.factory)
            snapshot = os.path.join(directory, "market-timeframe.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            self.assertEqual(manifest["row_counts"], {
                "market_timeframe_watch_v2": 2,
                "market_timeframe_results_v2": 2,
            })
            self.assertEqual(manifest["legacy_rows_verified"]["market_timeframe_watch"], 1)
            self.assertEqual(manifest["legacy_rows_verified"]["market_timeframe_results"], 1)
            self.assertEqual(manifest["processing_leases_omitted"], 1)
            first = migrator.import_snapshot(owner, snapshot, manifest)
            second = migrator.import_snapshot(owner, snapshot, manifest)
            self.assertEqual(first["tables"]["market_timeframe_watch_v2"]["inserted"], 2)
            self.assertEqual(first["tables"]["market_timeframe_results_v2"]["inserted"], 2)
            self.assertEqual(second["tables"]["market_timeframe_watch_v2"]["inserted"], 0)
            self.assertEqual(second["tables"]["market_timeframe_results_v2"]["unchanged"], 2)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT count(*) FROM controlador_market_timeframe_watch_v2 WHERE tenant_id=%s",
                                   (other.tenant_id,))
                    self.assertEqual(cursor.fetchone()[0], 0)
            with sqlite3.connect(source_path) as source:
                self.assertEqual(source.execute("SELECT count(*) FROM market_timeframe_processing_lease").fetchone()[0], 1)

    def test_conflict_rolls_back_other_table_inserts(self):
        owner = TenantContext("generic-market-conflict", "subject-c")
        other = TenantContext("generic-market-other", "subject-c")
        with tempfile.TemporaryDirectory() as directory:
            source_path = os.path.join(directory, "market-timeframe-monitor.sqlite3")
            self._source(source_path, owner, other)
            migrator = MarketTimeframeSQLitePostgresMigrator(source_path, self.factory)
            snapshot = os.path.join(directory, "market-timeframe.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO controlador_market_timeframe_watch_v2
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (owner.tenant_id, owner.subject_id, "EURUSD", "5m", 1, 100.0,
                         "2026-11-30T12:00:00+00:00", "SELL", "READY", None),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "market timeframe conflict"):
                migrator.import_snapshot(owner, snapshot, manifest)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT count(*) FROM controlador_market_timeframe_results_v2 WHERE tenant_id=%s",
                                   (owner.tenant_id,))
                    self.assertEqual(cursor.fetchone()[0], 0)
