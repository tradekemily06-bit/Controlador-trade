from __future__ import annotations

import unittest

from security.postgres_backup_control_migrations import (
    BackupControlMigration,
    PostgresBackupControlMigrationError,
    apply_backup_control_migrations,
)


class Cursor:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=None):
        self.connection.statements.append((sql, params))
        if self.connection.fail_on and self.connection.fail_on in sql:
            raise RuntimeError("database failure")

    def fetchone(self):
        return self.connection.schema_owner

    def fetchall(self):
        return list(self.connection.migration_rows)

    def close(self):
        self.connection.cursor_closed = True


class Connection:
    def __init__(self, *, schema_owner=("controlador_backup_scheduler_owner",), fail_on=None, migration_rows=()):
        self.schema_owner = schema_owner
        self.fail_on = fail_on
        self.migration_rows = tuple(migration_rows)
        self.statements = []
        self.commits = self.rollbacks = 0
        self.closed = self.cursor_closed = False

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
    backup_control_migrations_allowed = True

    def __init__(self, connection):
        self.connection = connection

    def __call__(self):
        return self.connection


class BackupControlMigrationTests(unittest.TestCase):
    def setUp(self):
        self.migrations = (
            BackupControlMigration(1, "history", ("CREATE TABLE backup_control.backup_runs (run_id UUID PRIMARY KEY)",)),
            BackupControlMigration(2, "index", ("CREATE INDEX backup_runs_id_idx ON backup_control.backup_runs (run_id)",)),
        )

    def test_applies_with_fixed_role_search_path_lock_and_one_transaction(self):
        connection = Connection()
        self.assertEqual(apply_backup_control_migrations(Factory(connection), self.migrations), 2)
        statements = [sql for sql, _ in connection.statements]
        self.assertIn("SET LOCAL ROLE controlador_backup_scheduler_owner", statements)
        self.assertIn("SET LOCAL search_path TO backup_control, pg_catalog", statements)
        self.assertTrue(any("pg_advisory_xact_lock" in sql for sql in statements))
        self.assertTrue(any("backup_control.schema_migrations" in sql for sql in statements))
        self.assertEqual((connection.commits, connection.rollbacks), (1, 0))
        self.assertTrue(connection.closed and connection.cursor_closed)

    def test_matching_history_is_not_reapplied(self):
        first = self.migrations[0]
        connection = Connection(migration_rows=((1, first.name, first.checksum),))
        apply_backup_control_migrations(Factory(connection), self.migrations)
        self.assertFalse(any(sql == first.statements[0] for sql, _ in connection.statements))
        self.assertTrue(any(sql == self.migrations[1].statements[0] for sql, _ in connection.statements))

    def test_wrong_or_missing_schema_owner_fails_before_role_or_ddl(self):
        for owner in (None, ("other_owner",)):
            with self.subTest(owner=owner):
                connection = Connection(schema_owner=owner)
                with self.assertRaises(PostgresBackupControlMigrationError):
                    apply_backup_control_migrations(Factory(connection), self.migrations)
                statements = [sql for sql, _ in connection.statements]
                self.assertNotIn("SET LOCAL ROLE controlador_backup_scheduler_owner", statements)
                self.assertFalse(any("CREATE TABLE" in sql for sql in statements))
                self.assertEqual(connection.rollbacks, 1)

    def test_history_mismatch_and_gap_fail_closed(self):
        cases = (
            ((1, "renamed", self.migrations[0].checksum),),
            ((1, self.migrations[0].name, self.migrations[0].checksum), (3, "gap", "0" * 64)),
        )
        for rows in cases:
            with self.subTest(rows=rows):
                connection = Connection(migration_rows=rows)
                with self.assertRaises(PostgresBackupControlMigrationError):
                    apply_backup_control_migrations(Factory(connection), self.migrations)
                self.assertEqual(connection.rollbacks, 1)
                self.assertEqual(connection.commits, 0)

    def test_newer_database_and_version_gap_are_rejected(self):
        connection = Connection(migration_rows=(
            (1, self.migrations[0].name, self.migrations[0].checksum),
            (2, self.migrations[1].name, self.migrations[1].checksum),
            (3, "future", "0" * 64),
        ))
        with self.assertRaisesRegex(PostgresBackupControlMigrationError, "newer"):
            apply_backup_control_migrations(Factory(connection), self.migrations)
        connection2 = Connection()
        with self.assertRaises(PostgresBackupControlMigrationError):
            apply_backup_control_migrations(Factory(connection2), (self.migrations[1],))
        self.assertEqual(connection2.statements, [])

    def test_requires_explicit_shared_database_and_migration_authority(self):
        class Unprivileged:
            shared_database = True
            def __call__(self):
                return Connection()
        with self.assertRaisesRegex(RuntimeError, "migration authority"):
            apply_backup_control_migrations(Unprivileged(), self.migrations)

        class Local:
            backup_control_migrations_allowed = True
            def __call__(self):
                return Connection()
        with self.assertRaisesRegex(RuntimeError, "shared PostgreSQL"):
            apply_backup_control_migrations(Local(), self.migrations)

    def test_database_failure_rolls_back_and_closes(self):
        connection = Connection(fail_on="CREATE TABLE backup_control.backup_runs")
        with self.assertRaisesRegex(RuntimeError, "database failure"):
            apply_backup_control_migrations(Factory(connection), self.migrations)
        self.assertEqual((connection.commits, connection.rollbacks), (0, 1))
        self.assertTrue(connection.closed and connection.cursor_closed)

    def test_checksum_is_stable_and_sensitive_to_sql(self):
        first = BackupControlMigration(1, "initial", ("CREATE TABLE a (id TEXT)",))
        self.assertEqual(first.checksum, BackupControlMigration(1, "initial", ("CREATE TABLE a (id TEXT)",)).checksum)
        self.assertNotEqual(first.checksum, BackupControlMigration(1, "initial", ("CREATE TABLE b (id TEXT)",)).checksum)


if __name__ == "__main__":
    unittest.main()
