from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from uuid import uuid4

_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None
    sql = None

from analysis.economic_calendar import CalendarImpact, CalendarStatus, EconomicCalendarEvent
from integration.economic_calendar_ingestion import SQLiteEconomicCalendarStore
from integration.economic_calendar_sqlite_postgres_migration import EconomicCalendarSQLitePostgresMigrator
from integration.postgres_tenant_connection_timeframe_storage import PostgresTenantConnectionTimeframeStorage


@unittest.skipUnless(_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLEconomicCalendarMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_calendar_migration_" + uuid4().hex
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

    @staticmethod
    def _event(event_id, observed_at, *, title="US CPI"):
        return EconomicCalendarEvent(
            source_id="official-us",
            source_event_id=event_id,
            source_url="https://www.bls.gov/news.release/cpi.htm",
            source_tier="OFFICIAL_PRIMARY",
            title=title,
            country_code="US",
            currency="USD",
            scheduled_at=datetime(2026, 12, 10, 13, 30, tzinfo=timezone.utc),
            observed_at=observed_at,
            impact=CalendarImpact.HIGH,
            status=CalendarStatus.SCHEDULED,
        )

    def test_calendar_history_imports_idempotently_and_preserves_observations(self):
        with tempfile.TemporaryDirectory() as directory:
            source_path = os.path.join(directory, "economic-calendar.sqlite3")
            source = SQLiteEconomicCalendarStore(source_path)
            source.initialize_schema()
            source.append_batch([
                self._event("cpi-dec", datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)),
                self._event("cpi-dec", datetime(2026, 11, 30, 12, 5, tzinfo=timezone.utc), title="US CPI revised"),
            ])
            migrator = EconomicCalendarSQLitePostgresMigrator(source_path, self.factory)
            snapshot = os.path.join(directory, "calendar.snapshot.json")
            manifest = migrator.export_snapshot(snapshot)
            self.assertEqual(manifest["observation_count"], 2)
            first = migrator.import_snapshot(snapshot, manifest)
            second = migrator.import_snapshot(snapshot, manifest)
            self.assertEqual(first["inserted"], 2)
            self.assertEqual(second["inserted"], 0)
            self.assertEqual(second["unchanged"], 2)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM controlador_economic_calendar_observations WHERE source_id=%s AND source_event_id=%s",
                        ("official-us", "cpi-dec"),
                    )
                    self.assertEqual(cursor.fetchone()[0], 2)
            self.assertTrue(os.path.isfile(source_path))

    def test_calendar_conflict_rolls_back_prior_observation_inserts(self):
        with tempfile.TemporaryDirectory() as directory:
            source_path = os.path.join(directory, "economic-calendar.sqlite3")
            source = SQLiteEconomicCalendarStore(source_path)
            source.initialize_schema()
            source.append_batch([
                self._event("cpi-a", datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)),
                self._event("cpi-b", datetime(2026, 11, 30, 12, 5, tzinfo=timezone.utc)),
            ])
            migrator = EconomicCalendarSQLitePostgresMigrator(source_path, self.factory)
            snapshot = os.path.join(directory, "calendar.snapshot.json")
            manifest = migrator.export_snapshot(snapshot)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO controlador_economic_calendar_observations
                        (source_id,source_event_id,observed_at,scheduled_at,scheduled_date,status,impact,payload_json)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                        ("official-us","cpi-b","2026-11-30T12:05:00+00:00",
                         "2026-12-10T13:30:00+00:00",None,"SCHEDULED","HIGH",
                         json.dumps({"title":"conflicting row"})),
                    )
                connection.commit()
            with self.assertRaisesRegex(ValueError, "observation conflict"):
                migrator.import_snapshot(snapshot, manifest)
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT count(*) FROM controlador_economic_calendar_observations")
                    self.assertEqual(cursor.fetchone()[0], 1)
