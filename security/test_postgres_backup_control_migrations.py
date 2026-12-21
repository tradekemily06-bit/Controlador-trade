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


    def test_schema_verifier_requires_explicit_read_only_authority(self):
        class UnprivilegedFactory:
            shared_database = True

            def __call__(self):
                raise AssertionError("connection must not be opened without verification authority")

        with self.assertRaisesRegex(
            PostgresBackupControlSchemaVerificationError,
            "verification authority",
        ):
            PostgresBackupControlSchemaVerifier(UnprivilegedFactory()).verify()

    def test_checksum_is_stable_and_sensitive_to_sql(self):
        first = BackupControlMigration(1, "initial", ("CREATE TABLE a (id TEXT)",))
        self.assertEqual(first.checksum, BackupControlMigration(1, "initial", ("CREATE TABLE a (id TEXT)",)).checksum)
        self.assertNotEqual(first.checksum, BackupControlMigration(1, "initial", ("CREATE TABLE b (id TEXT)",)).checksum)


# Real PostgreSQL coverage is opt-in and restricted to the repository's disposable CI database.
import os
from uuid import uuid4

from security.postgres_backup_control_schema import backup_control_migrations
from security.postgres_backup_control_schema_verifier import (
    PostgresBackupControlSchemaVerificationError,
    PostgresBackupControlSchemaVerifier,
)

_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql as pgsql
except ImportError:  # pragma: no cover - optional live integration dependency
    psycopg = None
    pgsql = None


@unittest.skipUnless(_DSN and psycopg is not None, "requires disposable PostgreSQL CI database and psycopg v3")
class BackupControlMigrationLiveTests(unittest.TestCase):
    GROUP_ROLES = (
        "controlador_backup_scheduler_owner",
        "controlador_backup_worker",
        "controlador_backup_schedule_admin",
        "controlador_backup_attestation_verifier",
    )
    LOGIN_ROLES = ("bc_backup_worker_login", "bc_backup_admin_login", "bc_backup_verifier_login")

    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_DSN, autocommit=True)
        with cls.admin.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_user")
            database, user = cursor.fetchone()
            if (database, user) != ("controlador_test", "controlador_test"):
                cls.admin.close()
                raise unittest.SkipTest("live backup-control test is restricted to disposable controlador_test CI database")
            for role_name in (*cls.GROUP_ROLES, *cls.LOGIN_ROLES):
                cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role_name,))
                if cursor.fetchone():
                    cls.admin.close()
                    raise unittest.SkipTest(
                        f"{role_name} already exists; refusing to mutate pre-existing database state"
                    )
            for role_name in cls.GROUP_ROLES:
                cursor.execute(
                    pgsql.SQL("CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
                    .format(pgsql.Identifier(role_name))
                )
            cursor.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public")
            cursor.execute(
                """
                SELECT n.nspname
                FROM pg_extension AS e
                JOIN pg_namespace AS n ON n.oid = e.extnamespace
                WHERE e.extname = 'pgcrypto'
                """
            )
            extension_schema = cursor.fetchone()[0]
            if extension_schema != "public":
                cursor.execute("ALTER EXTENSION pgcrypto SET SCHEMA public")
            cursor.execute(
                "SELECT to_regprocedure('public.gen_random_bytes(integer)') IS NOT NULL, to_regprocedure('public.digest(bytea,text)') IS NOT NULL"
            )
            if cursor.fetchone() != (True, True):
                cls.admin.close()
                raise unittest.SkipTest("disposable PostgreSQL CI database lacks pgcrypto functions in public")
            cursor.execute("GRANT controlador_backup_scheduler_owner TO controlador_test WITH INHERIT TRUE, SET TRUE")
            cursor.execute("CREATE ROLE bc_backup_worker_login LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT NOBYPASSRLS")
            cursor.execute("CREATE ROLE bc_backup_admin_login LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT NOBYPASSRLS")
            cursor.execute("CREATE ROLE bc_backup_verifier_login LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT NOBYPASSRLS")
            cursor.execute("GRANT controlador_backup_worker TO bc_backup_worker_login WITH INHERIT TRUE, SET TRUE")
            cursor.execute("GRANT controlador_backup_schedule_admin TO bc_backup_admin_login WITH INHERIT TRUE, SET TRUE")
            cursor.execute("GRANT controlador_backup_attestation_verifier TO bc_backup_verifier_login WITH INHERIT TRUE, SET TRUE")
            cursor.execute("CREATE SCHEMA backup_control AUTHORIZATION controlador_backup_scheduler_owner")
            cursor.execute("REVOKE ALL ON SCHEMA backup_control FROM PUBLIC")
        cls.tenant_schemas = ("bc_test_" + uuid4().hex, "bc_test_" + uuid4().hex)
        with cls.admin.cursor() as cursor:
            for schema_name in cls.tenant_schemas:
                cursor.execute(pgsql.SQL("CREATE SCHEMA {}").format(pgsql.Identifier(schema_name)))

    @classmethod
    def tearDownClass(cls):
        with cls.admin.cursor() as cursor:
            cursor.execute("RESET SESSION AUTHORIZATION")
            for schema_name in getattr(cls, "tenant_schemas", ()):
                cursor.execute(pgsql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(pgsql.Identifier(schema_name)))
            cursor.execute("DROP SCHEMA IF EXISTS backup_control CASCADE")
            cursor.execute("REVOKE controlador_backup_worker FROM bc_backup_worker_login")
            cursor.execute("REVOKE controlador_backup_schedule_admin FROM bc_backup_admin_login")
            cursor.execute("REVOKE controlador_backup_attestation_verifier FROM bc_backup_verifier_login")
            for role_name in reversed(cls.LOGIN_ROLES):
                cursor.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(role_name)))
            cursor.execute("REVOKE controlador_backup_scheduler_owner FROM controlador_test")
            for role_name in reversed(cls.GROUP_ROLES):
                cursor.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(pgsql.Identifier(role_name)))
        cls.admin.close()

    def test_two_tenant_search_paths_share_global_schema_without_direct_table_grants(self):
        migrations = backup_control_migrations()
        self.assertEqual(len(migrations), 4)
        for tenant_schema in self.tenant_schemas:
            class TenantContextFactory:
                shared_database = True
                backup_control_migrations_allowed = True

                def __call__(_self):
                    return psycopg.connect(
                        _DSN,
                        options=f"-c search_path={tenant_schema}",
                    )

            self.assertEqual(apply_backup_control_migrations(TenantContextFactory(), migrations), 4)

        with self.admin.cursor() as cursor:
            cursor.execute("SET ROLE controlador_backup_scheduler_owner")
            cursor.execute("SELECT version, name, checksum FROM backup_control.schema_migrations")
            history = cursor.fetchall()
            self.assertEqual([row[0] for row in history], [1, 2, 3, 4])
            cursor.execute("RESET ROLE")
            cursor.execute(
                """
                SELECT tablename, tableowner
                FROM pg_tables
                WHERE schemaname = 'backup_control'
                  AND tablename IN ('backup_policy', 'backup_schedule_audit', 'backup_schedules', 'backup_runs')
                ORDER BY tablename
                """
            )
            tables = cursor.fetchall()
            self.assertEqual([row[0] for row in tables], ["backup_policy", "backup_runs", "backup_schedule_audit", "backup_schedules"])
            self.assertTrue(all(row[1] == "controlador_backup_scheduler_owner" for row in tables))
            for role_name in self.GROUP_ROLES[1:]:
                cursor.execute("SELECT has_schema_privilege(%s, 'backup_control', 'USAGE')", (role_name,))
                self.assertTrue(cursor.fetchone()[0])
                cursor.execute(
                    """
                    SELECT
                        has_table_privilege(%s, 'backup_control.backup_schedules', 'SELECT'),
                        has_table_privilege(%s, 'backup_control.backup_runs', 'INSERT'),
                        has_schema_privilege(%s, 'backup_control', 'CREATE')
                    """,
                    (role_name, role_name, role_name),
                )
                self.assertEqual(cursor.fetchone(), (False, False, False))
            for tenant_schema in self.tenant_schemas:
                cursor.execute("SELECT count(*) FROM pg_tables WHERE schemaname = %s", (tenant_schema,))
                self.assertEqual(cursor.fetchone()[0], 0)

        class ReadOnlyVerifierFactory:
            shared_database = True
            backup_control_schema_verification_allowed = True

            def __call__(_self):
                return psycopg.connect(_DSN)

        verification = PostgresBackupControlSchemaVerifier(ReadOnlyVerifierFactory()).verify()
        self.assertTrue(verification["schema_verified"])
        self.assertEqual(verification["schema_version"], 4)
        self.assertFalse(verification["direct_table_grants"])
        self.assertFalse(verification["public_grants"])

    def test_z_database_operations_require_explicit_policy_and_enforce_lease_fencing(self):
        with self.admin.cursor() as cursor:
            cursor.execute("SET SESSION AUTHORIZATION bc_backup_worker_login")
            cursor.execute("SET ROLE controlador_backup_worker")
            with self.assertRaises(psycopg.Error):
                cursor.execute("SELECT backup_control.materialize_due_occurrences()")
            cursor.execute("RESET SESSION AUTHORIZATION")

            cursor.execute("SET SESSION AUTHORIZATION bc_backup_worker_login")
            cursor.execute("SET ROLE controlador_backup_worker")
            with self.assertRaises(psycopg.Error):
                cursor.execute(
                    """
                    SELECT backup_control.configure_backup_policy(
                        10, 5, 3600, 60, 3, 1, 30, ARRAY['TEMPORARY']
                    )
                    """
                )
            cursor.execute("RESET SESSION AUTHORIZATION")

            cursor.execute("SET SESSION AUTHORIZATION bc_backup_admin_login")
            cursor.execute("SET ROLE controlador_backup_schedule_admin")
            with self.assertRaises(psycopg.Error):
                cursor.execute(
                    """
                    SELECT backup_control.configure_backup_policy(
                        -1, 5, 3600, 60, 3, 1, 30, ARRAY['TEMPORARY']
                    )
                    """
                )
            cursor.execute(
                """
                SELECT backup_control.configure_backup_policy(
                    10, 5, 3600, 60, 3, 1, 30, ARRAY['TEMPORARY']
                )
                """
            )
            cursor.execute(
                "SELECT backup_control.create_backup_schedule(1, 'ci-test-policy-v1')"
            )
            schedule_id = cursor.fetchone()[0]
            cursor.execute(
                "SELECT backup_control.set_backup_schedule_enabled(%s, FALSE)",
                (schedule_id,),
            )
            self.assertTrue(cursor.fetchone()[0])
            cursor.execute(
                "SELECT backup_control.set_backup_schedule_enabled(%s, TRUE)",
                (schedule_id,),
            )
            self.assertTrue(cursor.fetchone()[0])
            with self.assertRaises(psycopg.Error):
                cursor.execute("SELECT * FROM backup_control.claim_backup_run()")
            cursor.execute("RESET SESSION AUTHORIZATION")
            cursor.execute(
                "UPDATE backup_control.backup_schedules SET next_run_at = clock_timestamp() - interval '1 millisecond' WHERE schedule_id = %s",
                (schedule_id,),
            )

            cursor.execute("SET SESSION AUTHORIZATION bc_backup_worker_login")
            cursor.execute("SET ROLE controlador_backup_worker")
            cursor.execute("SELECT backup_control.materialize_due_occurrences()")
            self.assertEqual(cursor.fetchone()[0], 1)
            cursor.execute("SELECT * FROM backup_control.claim_backup_run()")
            first_claim = cursor.fetchone()
            self.assertIsNotNone(first_claim)
            run_id, _schedule_id, _scheduled_for, attempt_one, fence_one, token_one, _expiry = first_claim
            self.assertEqual(attempt_one, 1)
            self.assertEqual(fence_one, 1)
            self.assertEqual(len(token_one), 32)

            cursor.execute(
                "SELECT backup_control.renew_backup_run_lease(%s, %s, %s)",
                (run_id, token_one, fence_one),
            )
            self.assertTrue(cursor.fetchone()[0])
            cursor.execute(
                "SELECT backup_control.fail_backup_run(%s, %s, %s, 'TEMPORARY')",
                (run_id, token_one, fence_one),
            )
            self.assertEqual(cursor.fetchone()[0], "RETRY")
            cursor.execute("RESET SESSION AUTHORIZATION")
            cursor.execute(
                "UPDATE backup_control.backup_runs SET available_at = clock_timestamp() - interval '1 second' WHERE run_id = %s",
                (run_id,),
            )
            cursor.execute("SET SESSION AUTHORIZATION bc_backup_worker_login")
            cursor.execute("SET ROLE controlador_backup_worker")
            cursor.execute("SELECT * FROM backup_control.claim_backup_run()")
            second_claim = cursor.fetchone()
            self.assertIsNotNone(second_claim)
            _run_id, _schedule_id, _scheduled_for, attempt_two, fence_two, token_two, _expiry = second_claim
            self.assertEqual(attempt_two, 2)
            self.assertEqual(fence_two, 2)
            cursor.execute(
                "SELECT backup_control.renew_backup_run_lease(%s, %s, %s)",
                (run_id, token_one, fence_one),
            )
            self.assertFalse(cursor.fetchone()[0])
            cursor.execute(
                "SELECT backup_control.fail_backup_run(%s, %s, %s, 'PERMANENT')",
                (run_id, token_two, fence_two),
            )
            self.assertEqual(cursor.fetchone()[0], "FAILED")
            cursor.execute("RESET SESSION AUTHORIZATION")
            cursor.execute(
                "SELECT status, fencing_token, attempt_count FROM backup_control.backup_runs WHERE run_id = %s",
                (run_id,),
            )
            self.assertEqual(cursor.fetchone(), ("FAILED", 2, 2))
            cursor.execute(
                """
                SELECT action, changed_by
                FROM backup_control.backup_schedule_audit
                WHERE schedule_id = %s
                ORDER BY changed_at, audit_id
                """,
                (schedule_id,),
            )
            audit_rows = cursor.fetchall()
            self.assertEqual([row[0] for row in audit_rows], ["CREATED", "DISABLED", "ENABLED"])
            self.assertTrue(all(row[1] == "bc_backup_admin_login" for row in audit_rows))

            cursor.execute("SET SESSION AUTHORIZATION bc_backup_admin_login")
            cursor.execute("SET ROLE controlador_backup_schedule_admin")
            cursor.execute(
                "SELECT backup_control.create_backup_schedule(1, 'ci-crash-recovery-v1')"
            )
            crash_schedule_id = cursor.fetchone()[0]
            cursor.execute("RESET SESSION AUTHORIZATION")
            cursor.execute(
                "UPDATE backup_control.backup_schedules SET next_run_at = clock_timestamp() - interval '1 millisecond' WHERE schedule_id = %s",
                (crash_schedule_id,),
            )
            cursor.execute("SET SESSION AUTHORIZATION bc_backup_worker_login")
            cursor.execute("SET ROLE controlador_backup_worker")
            cursor.execute("SELECT backup_control.materialize_due_occurrences()")
            self.assertEqual(cursor.fetchone()[0], 1)
            for expected_attempt in (1, 2, 3):
                cursor.execute("SELECT * FROM backup_control.claim_backup_run()")
                expired_claim = cursor.fetchone()
                self.assertIsNotNone(expired_claim)
                crash_run_id, _sid, _scheduled, attempt, _fence, _token, _lease = expired_claim
                self.assertEqual(attempt, expected_attempt)
                cursor.execute("RESET SESSION AUTHORIZATION")
                cursor.execute(
                    "UPDATE backup_control.backup_runs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE run_id = %s",
                    (crash_run_id,),
                )
                cursor.execute("SET SESSION AUTHORIZATION bc_backup_worker_login")
                cursor.execute("SET ROLE controlador_backup_worker")
            cursor.execute("SET ROLE controlador_backup_worker")
            cursor.execute("SELECT * FROM backup_control.claim_backup_run()")
            self.assertIsNone(cursor.fetchone())
            cursor.execute("RESET SESSION AUTHORIZATION")
            cursor.execute(
                "SELECT status, attempt_count, error_code FROM backup_control.backup_runs WHERE run_id = %s",
                (crash_run_id,),
            )
            self.assertEqual(cursor.fetchone(), ("FAILED", 3, "LEASE_EXHAUSTED"))

            cursor.execute("SET SESSION AUTHORIZATION bc_backup_admin_login")
            cursor.execute("SET ROLE controlador_backup_schedule_admin")
            cursor.execute(
                "SELECT backup_control.create_backup_schedule(1, 'ci-attestation-v1')"
            )
            attestation_schedule_id = cursor.fetchone()[0]
            cursor.execute("RESET SESSION AUTHORIZATION")
            cursor.execute(
                "UPDATE backup_control.backup_schedules SET next_run_at = clock_timestamp() - interval '1 millisecond' WHERE schedule_id = %s",
                (attestation_schedule_id,),
            )
            cursor.execute("SET SESSION AUTHORIZATION bc_backup_worker_login")
            cursor.execute("SET ROLE controlador_backup_worker")
            cursor.execute("SELECT backup_control.materialize_due_occurrences()")
            self.assertEqual(cursor.fetchone()[0], 1)
            cursor.execute("SELECT * FROM backup_control.claim_backup_run()")
            attestation_claim = cursor.fetchone()
            self.assertIsNotNone(attestation_claim)
            attestation_run_id, _sid, _scheduled, _attempt, attestation_fence, attestation_token, _expiry = attestation_claim
            attestation_ref = f"s3://backup-bucket/attestations/{attestation_run_id}/" + "c" * 64 + ".json"
            with self.assertRaises(psycopg.Error):
                cursor.execute(
                    """
                    SELECT backup_control.complete_backup_run(
                        %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    """,
                    (
                        attestation_run_id,
                        attestation_token,
                        attestation_fence,
                        "a" * 64,
                        "s3://backup-bucket/tenant-db/backup.dump",
                        "version-id-1",
                        "b" * 64,
                        "attestation:ci-run-1",
                        None,
                    ),
                )
            cursor.execute("RESET SESSION AUTHORIZATION")
            cursor.execute("SET SESSION AUTHORIZATION bc_backup_verifier_login")
            cursor.execute("SET ROLE controlador_backup_attestation_verifier")
            cursor.execute(
                """
                SELECT backup_control.complete_backup_run(
                    %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    attestation_run_id,
                    attestation_token,
                    attestation_fence,
                    "a" * 64,
                    "s3://backup-bucket/tenant-db/backup.dump",
                    "version-id-1",
                    "b" * 64,
                    attestation_ref,
                    "attestation-version-7",
                ),
            )
            self.assertTrue(cursor.fetchone()[0])
            cursor.execute("RESET SESSION AUTHORIZATION")
            cursor.execute(
                """
                SELECT status, artifact_sha256, object_version,
                       restore_evidence_sha256, attestation_ref, attestation_object_version
                FROM backup_control.backup_runs
                WHERE run_id = %s
                """,
                (attestation_run_id,),
            )
            self.assertEqual(
                cursor.fetchone(),
                (
                    "COMPLETED",
                    "a" * 64,
                    "version-id-1",
                    "b" * 64,
                    attestation_ref,
                    "attestation-version-7",
                ),
            )


if __name__ == "__main__":
    unittest.main()
