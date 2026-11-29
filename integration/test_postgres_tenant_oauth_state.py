from __future__ import annotations

import unittest

from integration.postgres_tenant_oauth_state import PostgresTenantOAuthStateStorage
from security.tenant_context import TenantContext


class Cursor:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=None):
        self.connection.statements.append((query, params))

    def fetchone(self):
        return self.connection.next_row

    def close(self):
        self.connection.cursor_closed = True


class Connection:
    def __init__(self, next_row=None):
        self.next_row = next_row
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.cursor_closed = False

    def cursor(self):
        return Cursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class Factory:
    shared_database = True
    production_durable = True

    def __init__(self, connection):
        self.connection = connection

    def __call__(self):
        return self.connection


class PostgresTenantOAuthStateStorageTests(unittest.TestCase):
    def setUp(self):
        self.connection = Connection()
        self.storage = PostgresTenantOAuthStateStorage(Factory(self.connection))
        self.owner = TenantContext("tenant-a", "subject-a")

    def test_requires_schema_initialization_before_use(self):
        with self.assertRaisesRegex(RuntimeError, "schema has not been initialized"):
            self.storage.consume_state("a" * 64, "2026-11-29T12:00:00+00:00")
        self.assertEqual(self.connection.statements, [])

    def test_issue_purges_expired_and_consumed_rows_then_inserts_scoped_hash(self):
        self.storage._schema_initialized = True
        self.storage.issue_state(
            "a" * 64, self.owner, "connection-a", "ctrader_open_api",
            "2026-11-29T12:10:00+00:00", "2026-11-29T12:00:00+00:00",
        )
        sql = [query for query, _ in self.connection.statements]
        self.assertIn("DELETE FROM controlador_tenant_oauth_states", sql[0])
        self.assertIn("INSERT INTO controlador_tenant_oauth_states", sql[1])
        self.assertEqual(self.connection.statements[1][1][:4], (
            "a" * 64, "tenant-a", "subject-a", "connection-a"
        ))
        self.assertEqual(self.connection.commits, 1)
        self.assertEqual(self.connection.rollbacks, 0)

    def test_consume_uses_conditional_atomic_update_returning(self):
        self.storage._schema_initialized = True
        self.connection.next_row = ("tenant-a", "subject-a", "connection-a", "ctrader_open_api")
        result = self.storage.consume_state("b" * 64, "2026-11-29T12:00:00+00:00")
        sql, params = self.connection.statements[0]
        self.assertIn("UPDATE controlador_tenant_oauth_states", sql)
        self.assertIn("consumed_at IS NULL", sql)
        self.assertIn("expires_at >", sql)
        self.assertIn("RETURNING tenant_id, subject_id, connection_id, provider_id", sql)
        self.assertEqual(params, ("2026-11-29T12:00:00+00:00", "b" * 64, "2026-11-29T12:00:00+00:00"))
        self.assertEqual(result, ("tenant-a", "subject-a", "connection-a", "ctrader_open_api"))
        self.assertEqual(self.connection.commits, 1)

    def test_invalid_digest_is_rejected_without_database_access(self):
        self.storage._schema_initialized = True
        self.assertIsNone(self.storage.consume_state("bad", "2026-11-29T12:00:00+00:00"))
        self.assertEqual(self.connection.statements, [])


if __name__ == "__main__":
    unittest.main()
