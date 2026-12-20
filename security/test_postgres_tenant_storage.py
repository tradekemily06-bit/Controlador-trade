from __future__ import annotations

import unittest

from security.postgres_tenant_storage import (
    PostgresTenantStorage,
    _unclassified_schema_tables,
)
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
        return None

    def fetchall(self):
        return []

    def close(self):
        self.connection.cursor_closed = True


class FakeConnection:
    def __init__(self, fail_on=None):
        self.fail_on = fail_on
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
    schema_migrations_allowed = True

    def __init__(self, connection):
        self.connection = connection

    def __call__(self):
        return self.connection


class PostgresTenantStorageTests(unittest.TestCase):
    def setUp(self):
        self.context = TenantContext("tenant-a", "user-a")
        self.connection = FakeConnection()
        self.storage = PostgresTenantStorage(AttestedFactory(self.connection))

    def test_requires_shared_database_but_tracks_durability_separately(self):
        def untrusted_factory():
            return FakeConnection()

        with self.assertRaisesRegex(RuntimeError, "shared PostgreSQL"):
            PostgresTenantStorage(untrusted_factory)

        class SharedOnly:
            shared_database = True
            production_durable = False

            def __call__(self):
                return FakeConnection()

        storage = PostgresTenantStorage(SharedOnly())
        self.assertTrue(storage.shared_database)
        self.assertFalse(storage.production_durable)
        self.assertFalse(storage.ready_for_production)

    def test_schema_initialization_is_required_before_readiness(self):
        self.assertFalse(self.storage.ready_for_production)
        self.storage.initialize_schema()
        self.assertTrue(self.storage.ready_for_production)
        self.assertEqual(self.connection.commits, 1)
        self.assertTrue(any("JSONB" in sql for sql, _ in self.connection.statements))

    def test_composed_postgres_migration_history_is_contiguous_through_version_33(self):
        self.storage.initialize_schema()
        applied_versions = [
            params[0]
            for sql, params in self.connection.statements
            if "INSERT INTO controlador_schema_migrations" in sql
            and isinstance(params, tuple)
            and len(params) == 3
        ]
        self.assertEqual(applied_versions, list(range(1, 34)))
        migration_21 = [
            params
            for sql, params in self.connection.statements
            if "INSERT INTO controlador_schema_migrations" in sql
            and isinstance(params, tuple)
            and len(params) == 3
            and params[0] == 21
        ]
        self.assertEqual(len(migration_21), 1)
        self.assertEqual(migration_21[0][1], "narrow_identity_membership_lookup")

    def test_supabase_data_api_default_privileges_are_revoked(self):
        self.storage.initialize_schema()
        statements = [sql for sql, _ in self.connection.statements]
        policy_migration = next(
            sql for sql in statements
            if "ALTER DEFAULT PRIVILEGES" in sql
        )
        self.assertIn("ALTER DEFAULT PRIVILEGES", policy_migration)
        self.assertIn("REVOKE ALL ON ALL TABLES", policy_migration)
        self.assertIn("relowner = migration_owner_oid", policy_migration)
        self.assertIn("relname LIKE 'controlador", policy_migration)
        self.assertNotIn("REVOKE ALL ON ALL TABLES IN SCHEMA", policy_migration)
        self.assertNotIn("REVOKE ALL ON ALL SEQUENCES IN SCHEMA", policy_migration)
        self.assertIn("p.proowner = migration_owner_oid", policy_migration)
        self.assertIn("ESCAPE '!'", policy_migration)
        self.assertNotIn("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA", policy_migration)
        self.assertIn("'anon', 'authenticated', 'service_role'", policy_migration)
        self.assertIn(
            "ALTER DEFAULT PRIVILEGES FOR ROLE %I REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC",
            policy_migration,
        )

    def test_pgcrypto_migration_uses_supabase_extensions_schema(self):
        self.storage.initialize_schema()
        statements = [sql for sql, _ in self.connection.statements]
        self.assertTrue(any(
            "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA extensions" in sql
            for sql in statements
        ))
        self.assertTrue(any(
            "extension_schema IS DISTINCT FROM 'extensions'" in sql
            for sql in statements
        ))
        self.assertTrue(any("extensions.hmac(" in sql for sql in statements))
        self.assertFalse(any("security.hmac(" in sql for sql in statements))

    def test_notification_migration_renames_provider_acceptance_state(self):
        self.storage.initialize_schema()
        statements = [sql for sql, _ in self.connection.statements]
        self.assertTrue(any(
            "RENAME COLUMN delivered_at TO provider_accepted_at" in sql
            for sql in statements
        ))
        self.assertTrue(any(
            "SET status='PROVIDER_ACCEPTED'" in sql
            for sql in statements
        ))
        self.assertTrue(any(
            "CHECK (status IN ('PENDING', 'IN_FLIGHT', 'PROVIDER_ACCEPTED', 'DEAD'))" in sql
            for sql in statements
        ))

    def test_durability_does_not_grant_runtime_schema_migration_authority(self):
        from unittest.mock import patch

        class RuntimeFactory(AttestedFactory):
            schema_migrations_allowed = False

        request_connection = FakeConnection()
        schema_connection = FakeConnection()
        request_factory = RuntimeFactory(request_connection)
        schema_factory = RuntimeFactory(schema_connection)
        storage = PostgresTenantStorage(
            request_factory,
            schema_connection_factory=schema_factory,
        )
        with patch.object(storage, "verify_schema") as verify:
            storage.initialize_schema()
        verify.assert_called_once_with(connection_factory=schema_factory)
        self.assertEqual(request_connection.statements, [])
        self.assertEqual(request_connection.commits, 0)
        self.assertEqual(schema_connection.statements, [])
        self.assertEqual(schema_connection.commits, 0)

    def test_schema_discovery_requires_explicit_table_classification(self):
        discovered = {
            "controlador_tenant_state",
            "controlador_schema_migrations",
            "controlador_new_customer_data",
        }
        classifications = {
            "controlador_tenant_state": "tenant_subject",
            "controlador_schema_migrations": "infrastructure",
        }
        self.assertEqual(
            _unclassified_schema_tables(discovered, classifications),
            ["controlador_new_customer_data"],
        )

    def test_schema_discovery_accepts_all_explicit_classifications(self):
        discovered = {"tenant_rows", "assistant_rows", "shared_calendar"}
        classifications = {
            "tenant_rows": "tenant_subject",
            "assistant_rows": "owner_bound",
            "shared_calendar": "shared_read_only",
        }
        self.assertEqual(_unclassified_schema_tables(discovered, classifications), [])

    def test_implements_full_atomic_list_contract(self):
        self.assertIsInstance(self.storage, TenantAtomicListStorage)

    def test_reads_are_scoped_by_tenant_and_subject(self):
        self.storage.get(self.context, " preferences ")
        sql, params = self.connection.statements[-1]
        self.assertIn("tenant_id=%s AND subject_id=%s AND key=%s", sql)
        self.assertEqual(params, ("tenant-a", "user-a", "preferences"))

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
        with self.assertRaisesRegex(RuntimeError, "simulated"):
            storage.put(self.context, "prefs", {"theme": "dark"})
        self.assertEqual(broken.rollbacks, 1)
        self.assertEqual(broken.commits, 0)
        self.assertTrue(broken.closed)
        self.assertTrue(broken.cursor_closed)


if __name__ == "__main__":
    unittest.main()
