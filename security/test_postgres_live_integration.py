from __future__ import annotations

"""Opt-in integration tests against a real PostgreSQL server.

Set CONTROLADOR_TEST_POSTGRES_DSN and install psycopg (v3) to run these.
Every test creates an isolated schema and drops it afterward; it never uses
or modifies the application's default schema.
"""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

_POSTGRES_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:  # pragma: no cover - depends on optional integration environment
    psycopg = None
    sql = None

from security.postgres_schema_migrations import (
    PostgresMigration,
    PostgresMigrationError,
    apply_postgres_migrations,
)
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext


@unittest.skipUnless(_POSTGRES_DSN and psycopg is not None,
                     "requires CONTROLADOR_TEST_POSTGRES_DSN and psycopg v3")
class PostgreSQLLiveIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_POSTGRES_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_test_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                # Schema is generated locally from hex; options cannot inject SQL.
                return psycopg.connect(
                    _POSTGRES_DSN,
                    options=f"-c search_path={self.schema}",
                )

        self.factory = Factory()
        self.storage = PostgresTenantStorage(self.factory)
        self.storage.initialize_schema()

    def tearDown(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                sql.Identifier(self.schema)
            ))

    def test_real_database_enforces_tenant_and_subject_scope(self):
        owner_a = TenantContext("tenant-a", "subject-a")
        owner_b = TenantContext("tenant-b", "subject-a")
        same_tenant_other_subject = TenantContext("tenant-a", "subject-b")

        self.storage.put(owner_a, "private", {"secret": "A"})
        self.assertEqual(self.storage.get(owner_a, "private"), {"secret": "A"})
        self.assertIsNone(self.storage.get(owner_b, "private"))
        self.assertIsNone(self.storage.get(same_tenant_other_subject, "private"))

    def test_concurrent_duplicate_append_is_serialized(self):
        context = TenantContext("tenant-concurrent", "subject")
        def append():
            return self.storage.append_unique_list_item(
                context, "events", {"event_id": "same-event"},
                unique_field="event_id", limit=100,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: append(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(
            self.storage.get(context, "events"),
            [{"event_id": "same-event"}],
        )

    def test_real_migration_runner_rejects_checksum_drift(self):
        migration = PostgresMigration(
            version=1,
            name="integration_checksum_probe",
            statements=("CREATE TABLE migration_probe (id INTEGER PRIMARY KEY)",),
        )
        self.assertEqual(apply_postgres_migrations(self.factory, (migration,)), 1)
        with self.factory() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE controlador_schema_migrations SET checksum=%s WHERE version=1",
                    ("0" * 64,),
                )
            connection.commit()

        with self.assertRaisesRegex(PostgresMigrationError, "history mismatch at version 1"):
            apply_postgres_migrations(self.factory, (migration,))


if __name__ == "__main__":
    unittest.main()
