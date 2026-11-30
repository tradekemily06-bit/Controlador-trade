from __future__ import annotations

import unittest

from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from security.tenant_storage import TenantAtomicListStorage


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.last_sql = ""

    def execute(self, sql, params=None):
        self.last_sql = sql
        self.connection.statements.append((sql, params))
        if self.connection.fail_on and self.connection.fail_on in sql:
            raise RuntimeError("simulated database failure")

    def fetchone(self):
        if "AS schema_valid" in self.last_sql:
            return (self.connection.schema_valid, self.connection.runtime_role_safe)
        return None

    def close(self):
        self.connection.cursor_closed = True


class FakeConnection:
    def __init__(self, fail_on=None, schema_valid=True, runtime_role_safe=True):
        self.fail_on = fail_on
        self.schema_valid = schema_valid
        self.runtime_role_safe = runtime_role_safe
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.cursor_closed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class AttestedFactory:
    shared_database = True
    production_durable = True

    def __init__(self, connection):
        self.connection = connection

    def __call__(self):
        return self.connection


class PostgresTenantStorageTests(unittest.TestCase):
    def setUp(self):
        self.context = TenantContext("tenant-a", "user-a")
        self.connection = FakeConnection()
        self.storage = PostgresTenantStorage(AttestedFactory(self.connection))
        self.storage.initialize_schema()
        # Keep each test's transaction assertions independent of schema setup.
        self.connection.statements.clear()
        self.connection.commits = 0

    def test_requires_explicit_shared_and_durable_provider_attestation(self):
        def untrusted_factory():
            return FakeConnection()

        with self.assertRaisesRegex(RuntimeError, "shared PostgreSQL"):
            PostgresTenantStorage(untrusted_factory)

        class SharedOnly:
            shared_database = True
            production_durable = False

            def __call__(self):
                return FakeConnection()

        with self.assertRaisesRegex(RuntimeError, "durability"):
            PostgresTenantStorage(SharedOnly())

    def test_schema_initialization_is_required_before_readiness(self):
        connection = FakeConnection()
        storage = PostgresTenantStorage(AttestedFactory(connection))
        self.assertFalse(storage.ready_for_production)
        storage.initialize_schema()
        self.assertTrue(storage.ready_for_production)
        self.assertEqual(connection.commits, 1)
        self.assertTrue(any("jsonb" in sql.lower() for sql, _ in connection.statements))
        self.assertFalse(any("CREATE TABLE" in sql.upper() for sql, _ in connection.statements))
        verification_sql = next(sql for sql, _ in connection.statements if "AS schema_valid" in sql)
        self.assertIn("indexdef LIKE", verification_sql)
        self.assertIn("(tenant_id, subject_id, updated_at)", verification_sql)
        self.assertIn("relrowsecurity", verification_sql)
        self.assertIn("relforcerowsecurity", verification_sql)
        self.assertIn("controlador_tenant_subject_isolation", verification_sql)
        self.assertIn("PRIMARY KEY (tenant_id, subject_id, snapshot_sha256)", verification_sql)
        self.assertIn("controlador_tenant_state_receipts_immutable", verification_sql)
        self.assertIn("app.tenant_id", verification_sql)
        self.assertIn("app.subject_id", verification_sql)
        self.assertIn("rolbypassrls", verification_sql)
        self.assertIn("rolsuper", verification_sql)
        self.assertIn("relowner", verification_sql)

    def test_rejects_superuser_bypassrls_or_table_owner_runtime_role(self):
        connection = FakeConnection(runtime_role_safe=False)
        storage = PostgresTenantStorage(AttestedFactory(connection))
        with self.assertRaisesRegex(RuntimeError, "must not be superuser"):
            storage.initialize_schema()
        self.assertFalse(storage.ready_for_production)
        self.assertEqual(connection.rollbacks, 1)

    def test_incompatible_existing_schema_never_becomes_ready(self):
        connection = FakeConnection(schema_valid=False)
        storage = PostgresTenantStorage(AttestedFactory(connection))
        with self.assertRaisesRegex(RuntimeError, "schema verification failed"):
            storage.initialize_schema()
        self.assertFalse(storage.ready_for_production)
        self.assertEqual(connection.commits, 0)
        self.assertEqual(connection.rollbacks, 1)
        self.assertTrue(connection.closed)

    def test_failed_schema_recheck_revokes_previous_readiness(self):
        connection = FakeConnection()
        storage = PostgresTenantStorage(AttestedFactory(connection))
        storage.initialize_schema()
        self.assertTrue(storage.ready_for_production)
        connection.schema_valid = False
        with self.assertRaisesRegex(RuntimeError, "schema verification failed"):
            storage.initialize_schema()
        self.assertFalse(storage.ready_for_production)

    def test_all_repository_operations_fail_closed_before_schema_initialization(self):
        connection = FakeConnection()
        storage = PostgresTenantStorage(AttestedFactory(connection))
        with self.assertRaisesRegex(RuntimeError, "schema is not initialized"):
            storage.get(self.context, "prefs")
        with self.assertRaisesRegex(RuntimeError, "schema is not initialized"):
            storage.put(self.context, "prefs", {"theme": "dark"})
        with self.assertRaisesRegex(RuntimeError, "schema is not initialized"):
            storage.append_unique_list_item(
                self.context, "events", {"id": "one"}, unique_field="id", limit=20
            )
        self.assertEqual(connection.statements, [])

    def test_implements_full_atomic_list_contract(self):
        self.assertIsInstance(self.storage, TenantAtomicListStorage)

    def test_reads_are_scoped_by_tenant_and_subject(self):
        self.storage.get(self.context, " preferences ")
        sql, params = self.connection.statements[-1]
        self.assertIn("tenant_id=%s AND subject_id=%s AND key=%s", sql)
        self.assertEqual(params, ("tenant-a", "user-a", "preferences"))
        context_statements = [
            (statement, bound)
            for statement, bound in self.connection.statements
            if "set_config" in statement
        ]
        self.assertEqual(
            context_statements,
            [
                ("SELECT set_config('app.tenant_id', %s, true)", ("tenant-a",)),
                ("SELECT set_config('app.subject_id', %s, true)", ("user-a",)),
            ],
        )

    def test_write_operations_bind_owner_and_use_transactions(self):
        self.storage.put(self.context, "prefs", {"theme": "dark"})
        self.storage.delete(self.context, "prefs")
        self.assertEqual(self.connection.commits, 2)
        for sql, params in self.connection.statements:
            if "INSERT INTO controlador_tenant_state" in sql or "DELETE FROM controlador_tenant_state" in sql:
                self.assertIn("tenant-a", params)
                self.assertIn("user-a", params)

    def test_atomic_list_methods_use_transactional_advisory_locks(self):
        self.assertTrue(self.storage.append_unique_list_item(
            self.context, "events", {"id": "one"}, unique_field="id", limit=20
        ))
        self.assertTrue(self.storage.put_if_absent_with_index(
            self.context, "records/one", {"id": "one"}, "records/index",
            {"id": "one"}, unique_field="id", limit=20
        ))
        self.assertEqual(self.storage.upsert_unique_list_item(
            self.context, "connections", {"provider": "demo", "connection_id": "c1"},
            unique_fields=("provider",), limit=10
        )["connection_id"], "c1")
        self.assertFalse(self.storage.update_list_item(
            self.context, "connections", match_field="connection_id",
            match_value="missing", updates={"status": "ok"}
        ))
        self.assertFalse(self.storage.update_list_item_unique(
            self.context, "connections", match_field="connection_id",
            match_value="missing", updates={"provider": "demo"},
            unique_fields=("provider",)
        ))
        advisory = [sql for sql, _ in self.connection.statements if "pg_advisory_xact_lock" in sql]
        self.assertGreaterEqual(len(advisory), 4)
        self.assertGreaterEqual(self.connection.commits, 5)

    def test_invalid_json_and_tenant_context_fail_before_database_access(self):
        with self.assertRaises(ValueError):
            self.storage.put(self.context, "bad", float("nan"))
        with self.assertRaises(PermissionError):
            self.storage.get(None, "prefs")
        self.assertEqual(self.connection.statements, [])

    def test_database_error_rolls_back_and_closes_connection(self):
        broken = FakeConnection(fail_on="INSERT INTO controlador_tenant_state")
        storage = PostgresTenantStorage(AttestedFactory(broken))
        storage.initialize_schema()
        broken.statements.clear()
        broken.commits = 0
        with self.assertRaisesRegex(RuntimeError, "simulated"):
            storage.put(self.context, "prefs", {"theme": "dark"})
        self.assertEqual(broken.rollbacks, 1)
        self.assertEqual(broken.commits, 0)
        self.assertTrue(broken.closed)
        self.assertTrue(broken.cursor_closed)


if __name__ == "__main__":
    unittest.main()
