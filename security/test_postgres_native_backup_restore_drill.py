from __future__ import annotations

import os
import tempfile
import unittest
from uuid import uuid4

_DSN_SERVICE_FILE = os.getenv("CONTROLADOR_TEST_PG_SERVICE_FILE", "").strip()
_DSN_PASSFILE = os.getenv("CONTROLADOR_TEST_PG_PASSFILE", "").strip()
_POSTGRES_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
except ImportError:
    psycopg = None

from core.postgres_native_backup import PostgresNativeBackup
from core.postgres_isolated_restore import restore_dump_to_isolated_database


@unittest.skipUnless(
    _DSN_SERVICE_FILE and _DSN_PASSFILE and _POSTGRES_DSN and psycopg is not None,
    "requires CI PostgreSQL TLS service and pass files",
)
class PostgreSQLNativeBackupRestoreDrillTests(unittest.TestCase):
    def test_real_pg_dump_and_isolated_pg_restore_preserve_source(self):
        schema = "backup_drill_" + uuid4().hex
        table = "proof_" + uuid4().hex[:12]
        target_database = "controlador_restore_sandbox"
        service_file = _DSN_SERVICE_FILE
        passfile = _DSN_PASSFILE
        source_conninfo = psycopg.conninfo.conninfo_to_dict(_POSTGRES_DSN)
        source_conninfo.update({
            "sslmode": "verify-full",
            "sslrootcert": os.path.join(os.getenv("CONTROLADOR_TEST_PG_TLS_DIR", ""), "server.crt"),
        })
        target_conninfo = dict(source_conninfo)
        target_conninfo["dbname"] = target_database
        target_service = "restore_target"

        with tempfile.TemporaryDirectory(prefix="controlador-pg-restore-drill-") as directory:
            target_created = False
            source_created = False
            artifact = None
            try:
                with psycopg.connect(**source_conninfo, autocommit=True) as connection:
                    with connection.cursor() as cursor:
                        cursor.execute(f'CREATE SCHEMA "{schema}"')
                        source_created = True
                        cursor.execute(f'CREATE TABLE "{schema}"."{table}" (id INTEGER PRIMARY KEY, proof TEXT NOT NULL)')
                        cursor.execute(f'INSERT INTO "{schema}"."{table}" VALUES (1, %s)', ("source-survives-restore",))
                        cursor.execute(f'CREATE DATABASE "{target_database}"')
                        target_created = True

                native = PostgresNativeBackup(
                    service_name="backup_source",
                    service_file=service_file,
                    passfile=passfile,
                    output_directory=directory,
                    pg_dump=os.getenv("CONTROLADOR_TEST_PG_DUMP_BIN", "pg_dump"),
                    pg_restore=os.getenv("CONTROLADOR_TEST_PG_RESTORE_BIN", "pg_restore"),
                    psql=os.getenv("CONTROLADOR_TEST_PSQL_BIN", "psql"),
                    timeout_seconds=180,
                )
                artifact = native.create_dump(database_id="ci-restore-drill", backup_id=uuid4().hex)
                self.assertGreater(artifact.size_bytes, 0)
                self.assertEqual(len(artifact.sha256), 64)

                result = restore_dump_to_isolated_database(
                    artifact.path,
                    source_database_name="controlador_test",
                    target_service_name=target_service,
                    expected_target_database_name=target_database,
                    service_file=service_file,
                    passfile=passfile,
                    pg_restore=os.getenv("CONTROLADOR_TEST_PG_RESTORE_BIN", "pg_restore"),
                    psql=os.getenv("CONTROLADOR_TEST_PSQL_BIN", "psql"),
                    timeout_seconds=180,
                )
                self.assertEqual(result["status"], "RESTORE_COMPLETED_TO_ISOLATED_TARGET")
                self.assertTrue(result["target_was_empty_before_restore"])
                self.assertFalse(result["live_database_modified"])

                with psycopg.connect(**target_conninfo) as restored:
                    with restored.cursor() as cursor:
                        cursor.execute(f'SELECT proof FROM "{schema}"."{table}" WHERE id=1')
                        self.assertEqual(cursor.fetchone()[0], "source-survives-restore")
                with psycopg.connect(**source_conninfo) as source:
                    with source.cursor() as cursor:
                        cursor.execute(f'SELECT proof FROM "{schema}"."{table}" WHERE id=1')
                        self.assertEqual(cursor.fetchone()[0], "source-survives-restore")
            finally:
                try:
                    with psycopg.connect(**source_conninfo, autocommit=True) as connection:
                        with connection.cursor() as cursor:
                            if target_created:
                                cursor.execute(f'DROP DATABASE IF EXISTS "{target_database}"')
                            if source_created:
                                cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                except Exception:
                    pass
                if artifact is not None:
                    artifact.path.unlink(missing_ok=True)
                    artifact.manifest_path.unlink(missing_ok=True)
