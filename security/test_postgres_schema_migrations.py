from __future__ import annotations

import unittest

from security.postgres_schema_migrations import (
    PostgresMigration,
    PostgresMigrationError,
    apply_postgres_migrations,
)


class Cursor:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=None):
        self.connection.statements.append((sql, params))
        if self.connection.fail_on and self.connection.fail_on in sql:
            raise RuntimeError("database failure")

    def fetchall(self):
        return []

    def close(self):
        self.connection.cursor_closed = True


class Connection:
    def __init__(self, fail_on=None):
        self.fail_on = fail_on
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


class PostgresSchemaMigrationTests(unittest.TestCase):
    def setUp(self):
        self.migrations = (
            PostgresMigration(1, "initial", ("CREATE TABLE example (id TEXT PRIMARY KEY)",)),
            PostgresMigration(2, "index", ("CREATE INDEX example_id_idx ON example (id)",)),
        )

    def test_applies_versioned_statements_in_one_transaction(self):
        connection = Connection()
        result = apply_postgres_migrations(Factory(connection), self.migrations)
        self.assertEqual(result, 2)
        self.assertEqual(connection.commits, 1)
        self.assertEqual(connection.rollbacks, 0)
        self.assertTrue(connection.closed)
        self.assertTrue(any("controlador_schema_migrations" in sql for sql, _ in connection.statements))
        self.assertTrue(any("pg_advisory_xact_lock" in sql for sql, _ in connection.statements))

    def test_rejects_version_gaps_before_connecting(self):
        connection = Connection()
        with self.assertRaises(PostgresMigrationError):
            apply_postgres_migrations(Factory(connection), (self.migrations[1],))
        self.assertEqual(connection.statements, [])

    def test_rejects_unattested_provider(self):
        def factory():
            return Connection()
        with self.assertRaisesRegex(RuntimeError, "shared PostgreSQL"):
            apply_postgres_migrations(factory, self.migrations)

    def test_database_failure_rolls_back(self):
        connection = Connection(fail_on="CREATE TABLE example")
        with self.assertRaisesRegex(RuntimeError, "database failure"):
            apply_postgres_migrations(Factory(connection), self.migrations)
        self.assertEqual(connection.commits, 0)
        self.assertEqual(connection.rollbacks, 1)
        self.assertTrue(connection.closed)
        self.assertTrue(connection.cursor_closed)

    def test_checksum_is_stable_and_changes_with_statement(self):
        first = PostgresMigration(1, "initial", ("CREATE TABLE a (id TEXT)",))
        same = PostgresMigration(1, "initial", ("CREATE TABLE a (id TEXT)",))
        changed = PostgresMigration(1, "initial", ("CREATE TABLE b (id TEXT)",))
        self.assertEqual(first.checksum, same.checksum)
        self.assertNotEqual(first.checksum, changed.checksum)


if __name__ == "__main__":
    unittest.main()
