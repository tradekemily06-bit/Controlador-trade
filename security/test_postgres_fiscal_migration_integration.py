from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from uuid import uuid4

_POSTGRES_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:  # pragma: no cover - optional live integration dependency
    psycopg = None
    sql = None

from finance.tenant_fiscal_store import TenantFiscalStoreFactory
from security.tenant_context import TenantContext
from integration.postgres_tenant_connection_timeframe_storage import (
    PostgresTenantConnectionTimeframeStorage,
)
from core.tenant_fiscal_sqlite_postgres_migration import (
    TenantFiscalSQLitePostgresMigrator,
)


@unittest.skipUnless(_POSTGRES_DSN and psycopg is not None,
                     "requires CONTROLADOR_TEST_POSTGRES_DSN and psycopg v3")
class TenantFiscalSQLitePostgresMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_POSTGRES_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_fiscal_migration_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self._drop_schema)
        self.temp = tempfile.TemporaryDirectory(prefix="controlador-fiscal-migration-")
        self.addCleanup(self.temp.cleanup)

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(
                    _POSTGRES_DSN,
                    options=f"-c search_path={self.schema}",
                )

        self.connection_factory = Factory()
        self.storage = PostgresTenantConnectionTimeframeStorage(self.connection_factory)
        self.storage.initialize_schema()
        self.runtime_dir = os.path.join(self.temp.name, "runtime")
        self.source_factory = TenantFiscalStoreFactory(self.runtime_dir)
        self.context = TenantContext("tenant-fiscal-migration", "subject-a")
        self.repositories = self.source_factory.get(self.context)

    def _drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                sql.Identifier(self.schema)
            ))

    def _seed_source(self):
        self.repositories.reserve.update_rates(
            self.repositories.owner_id, {"BR_DAY_TRADE": 20.0}
        )
        self.repositories.reserve.record_realized_result(
            self.repositories.owner_id,
            {
                "category": "BR_DAY_TRADE",
                "realized_result_brl": 125.0,
                "reference": "migration-reserve-001",
                "occurred_on": "2026-11-30",
                "notes": "SQLite source record",
            },
        )
        self.repositories.foreign_pending.add(
            self.repositories.owner_id,
            {
                "reference": "migration-foreign-001",
                "instrument": "ETF",
                "jurisdiction": "US",
                "original_currency": "USD",
                "original_amount": 75.0,
                "occurred_on": "2026-11-30",
            },
        )
        self.repositories.domestic_pending.add(
            self.repositories.owner_id,
            {
                "reference": "migration-domestic-001",
                "instrument": "WIN",
                "occurred_on": "2026-11-30",
            },
        )

    def _migrator(self):
        return TenantFiscalSQLitePostgresMigrator(
            self.source_factory, self.storage
        )

    def test_export_import_is_owner_scoped_and_idempotent(self):
        self._seed_source()
        directory = os.path.join(self.temp.name, "exports")
        os.makedirs(directory)
        snapshot = os.path.join(directory, "fiscal.sqlite3")
        exported = self._migrator().export_snapshot(self.context, snapshot)
        self.assertEqual(exported["status"], "EXPORTED")
        self.assertTrue(os.path.isfile(snapshot))
        self.assertTrue(os.path.isfile(exported["manifest"]))

        migrator = self._migrator()
        first = migrator.import_snapshot(
            self.context, snapshot, exported["manifest"]
        )
        self.assertEqual(first["status"], "IMPORTED")
        self.assertTrue(first["idempotent"])
        self.assertGreater(sum(first["inserted"].values()), 0)

        second = migrator.import_snapshot(
            self.context, snapshot, exported["manifest"]
        )
        self.assertEqual(second["status"], "IMPORTED")
        self.assertTrue(second["idempotent"])
        self.assertEqual(sum(second["inserted"].values()), 0)
        self.assertGreater(sum(second["unchanged"].values()), 0)

        recovered = TenantFiscalStoreFactory(
            os.path.join(self.temp.name, "shared-runtime"), storage=self.storage
        ).get(self.context)
        self.assertEqual(recovered.reserve.settings(recovered.owner_id)["BR_DAY_TRADE"], 20.0)
        self.assertEqual(recovered.foreign_pending.list_pending(recovered.owner_id)["total"], 1)
        self.assertEqual(recovered.domestic_pending.list_pending(recovered.owner_id)["total"], 1)

        other = TenantContext("tenant-fiscal-migration", "subject-b")
        with self.assertRaisesRegex(ValueError, "manifest, owner"):
            migrator.import_snapshot(other, snapshot, exported["manifest"])

    def test_conflicting_row_rolls_back_prior_table_inserts(self):
        self._seed_source()
        directory = os.path.join(self.temp.name, "exports")
        os.makedirs(directory)
        snapshot = os.path.join(directory, "fiscal.sqlite3")
        exported = self._migrator().export_snapshot(self.context, snapshot)

        source_db = sqlite3.connect(snapshot)
        try:
            columns = [row[1] for row in source_db.execute(
                "PRAGMA table_info(fiscal_reserve_pending_domestic)"
            ).fetchall()]
            primary_key = [
                row[1] for row in sorted(
                    (row for row in source_db.execute(
                        "PRAGMA table_info(fiscal_reserve_pending_domestic)"
                    ).fetchall() if row[5]),
                    key=lambda row: row[5],
                )
            ]
            source_row = source_db.execute(
                "SELECT * FROM fiscal_reserve_pending_domestic LIMIT 1"
            ).fetchone()
        finally:
            source_db.close()
        self.assertIsNotNone(source_row)
        mutable = next(
            name for name in columns
            if name not in primary_key and name != "owner_id"
            and isinstance(source_row[columns.index(name)], str)
        )
        conflicting = list(source_row)
        conflicting[columns.index(mutable)] = "deliberate-conflict"

        connection = self.connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                        sql.Identifier("controlador_fiscal_reserve_pending_domestic"),
                        sql.SQL(", ").join(map(sql.Identifier, columns)),
                        sql.SQL(", ").join(sql.Placeholder() for _ in columns),
                    ),
                    tuple(conflicting),
                )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RuntimeError, "conflicting existing fiscal row"):
            self._migrator().import_snapshot(
                self.context, snapshot, exported["manifest"]
            )

        check = self.connection_factory()
        try:
            with check.cursor() as cursor:
                for table in (
                    "controlador_fiscal_reserve_settings",
                    "controlador_fiscal_reserve_entries",
                    "controlador_fiscal_reserve_pending_foreign",
                    "controlador_fiscal_pending_reviews",
                ):
                    cursor.execute(
                        sql.SQL("SELECT COUNT(*) FROM {} WHERE owner_id=%s").format(
                            sql.Identifier(table)
                        ),
                        (self.repositories.owner_id,),
                    )
                    self.assertEqual(cursor.fetchone()[0], 0)
        finally:
            check.close()
