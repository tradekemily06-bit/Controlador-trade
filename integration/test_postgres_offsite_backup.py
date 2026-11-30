from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.encrypted_offsite_backup import EncryptedOffsiteBackupService
from integration.postgres_offsite_backup import PostgresOffsiteBackupService
from core.sqlite_backup_scheduler import SQLiteBackupScheduler


class MemoryObjectStore:
    def __init__(self):
        self.objects = {}

    def put_file(self, object_key, file_path, *, metadata, if_absent):
        if if_absent and object_key in self.objects:
            raise FileExistsError(object_key)
        self.objects[object_key] = Path(file_path).read_bytes()

    def download_file(self, object_key, file_path):
        Path(file_path).write_bytes(self.objects[object_key])


class TestKMS:
    def __init__(self):
        self.key = b"K" * 32

    def wrap_data_key(self, data_key):
        import os
        nonce = os.urandom(12)
        return "test-kms-key", nonce + AESGCM(self.key).encrypt(nonce, data_key, b"test")

    def unwrap_data_key(self, key_id, wrapped_key):
        if key_id != "test-kms-key":
            raise ValueError("unknown key")
        nonce, ciphertext = wrapped_key[:12], wrapped_key[12:]
        return AESGCM(self.key).decrypt(nonce, ciphertext, b"test")


class FakeCursor:
    def __init__(self, database_name):
        self.database_name = database_name
        self.row = None

    def execute(self, query):
        if "SHOW server_version_num" in query:
            self.row = (170003,)
        elif "SELECT current_database()" in query:
            self.row = (self.database_name, 1)
        else:
            raise AssertionError(f"unexpected query: {query}")

    def fetchone(self):
        return self.row

    def close(self):
        pass


class FakeConnection:
    def __init__(self, database_name):
        self.database_name = database_name

    def cursor(self):
        return FakeCursor(self.database_name)

    def close(self):
        pass


class FakeConnectionFactory:
    shared_database = True
    production_durable = False

    def __init__(self, database_name):
        self.database_name = database_name

    def __call__(self):
        return FakeConnection(self.database_name)

    def pg_cli_environment(self, directory):
        os.makedirs(directory, mode=0o700, exist_ok=True)
        return {
            "PGHOST": "db.example",
            "PGPORT": "5432",
            "PGDATABASE": self.database_name,
            "PGUSER": "backup",
            "PGSSLMODE": "verify-full",
        }


class PostgresOffsiteBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.object_store = MemoryObjectStore()
        self.kms = TestKMS()
        self.encrypted = EncryptedOffsiteBackupService(
            self.object_store, self.kms, temporary_directory=self.root / "tmp"
        )

    def tearDown(self):
        self.temp.cleanup()

    def _run_client(self, command, **kwargs):
        if command[-1:] == ["--version"] or (len(command) >= 2 and command[1] == "--version"):
            executable = Path(command[0]).name
            name = "pg_dump" if "pg_dump" in executable else "pg_restore"
            return CompletedProcess(command, 0, stdout=f"{name} (PostgreSQL) 17.3\n".encode(), stderr=b"")
        if "--file" in command:
            output = Path(command[command.index("--file") + 1])
            output.write_bytes(b"PGDMP-test-custom-archive")
            return CompletedProcess(command, 0, stdout=b"", stderr=b"")
        if "--list" in command:
            return CompletedProcess(command, 0, stdout=b"; TOC Entries: 1\n", stderr=b"")
        return CompletedProcess(command, 0, stdout=b"", stderr=b"")

    def test_pg_dump_archive_is_encrypted_and_uploaded_offsite(self):
        source = FakeConnectionFactory("controlador_prod")
        service = PostgresOffsiteBackupService(source, self.encrypted)
        with patch("integration.postgres_offsite_backup.subprocess.run", side_effect=self._run_client):
            result = service.backup()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["results"][0]["backup_format"], "postgresql")
        object_key = result["results"][0]["object_key"]
        self.assertTrue(object_key.startswith("controlador/backups/controlador_prod/"))
        self.assertNotIn(b"PGDMP-test-custom-archive", self.object_store.objects[object_key])
        self.assertEqual(result["restore_drill"], "NOT_RUN")

    def test_pg_dump_backup_runs_real_restore_workflow_against_disposable_database(self):
        source = FakeConnectionFactory("controlador_prod")
        target = FakeConnectionFactory("controlador_restore_ci")
        service = PostgresOffsiteBackupService(
            source,
            self.encrypted,
            restore_connection_factory=target,
            restore_drill_enabled=True,
            restore_target_acknowledged=True,
        )
        with patch("integration.postgres_offsite_backup.subprocess.run", side_effect=self._run_client) as run:
            result = service.backup()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["restore_drill"], "PASSED")
        self.assertTrue(service.readiness_report()["backup_restore_verified"])
        commands = [call.args[0] for call in run.call_args_list]
        self.assertTrue(any("pg_dump" in command[0] and "--format=custom" in command for command in commands))
        self.assertTrue(any("pg_restore" in command[0] and "--single-transaction" in command for command in commands))

    def test_composite_scheduler_accepts_delegated_fiscal_backup_and_pg_dump_result(self):
        class LocalBackup:
            def backup(self):
                return {"results": [{"id": "market", "status": "BACKUP_CREATED"}]}
        class FiscalBackup:
            def backup_all_managed_shards(self):
                return {"status": "SHARED_POSTGRES_BACKUP_DELEGATED", "results": []}
        class PgBackup:
            def backup(self):
                return {"status": "SUCCESS", "results": [{"status": "BACKUP_CREATED"}]}
        scheduler = SQLiteBackupScheduler(
            LocalBackup(),
            additional_backup_services=(FiscalBackup(), PgBackup()),
            interval_seconds=3600,
        )
        result = scheduler.run_once()
        self.assertEqual(result["last_status"], "SUCCESS")
        self.assertEqual(
            result["last_result"]["components"]["additional_2"]["status"],
            "SUCCESS",
        )
        self.assertEqual(
            result["last_result"]["postgres_restore_drill"],
            "NOT_CONFIGURED",
        )

    def test_restore_drill_rejects_non_disposable_target_database(self):
        with self.assertRaisesRegex(ValueError, "disposable"):
            PostgresOffsiteBackupService(
                FakeConnectionFactory("controlador_prod"),
                self.encrypted,
                restore_connection_factory=FakeConnectionFactory("production_copy"),
                restore_drill_enabled=True,
                restore_target_acknowledged=True,
            )

    def test_restore_drill_requires_explicit_acknowledgement(self):
        with self.assertRaisesRegex(ValueError, "acknowledgement"):
            PostgresOffsiteBackupService(
                FakeConnectionFactory("controlador_prod"),
                self.encrypted,
                restore_connection_factory=FakeConnectionFactory("controlador_restore_ci"),
                restore_drill_enabled=True,
                restore_target_acknowledged=False,
            )

    def test_older_pg_dump_client_fails_closed(self):
        service = PostgresOffsiteBackupService(
            FakeConnectionFactory("controlador_prod"), self.encrypted
        )
        def old_client(command, **kwargs):
            if command[-1:] == ["--version"] or (len(command) >= 2 and command[1] == "--version"):
                executable = Path(command[0]).name
                name = "pg_dump" if "pg_dump" in executable else "pg_restore"
                return CompletedProcess(command, 0, stdout=f"{name} (PostgreSQL) 15.4\n".encode(), stderr=b"")
            return self._run_client(command, **kwargs)
        with patch("integration.postgres_offsite_backup.subprocess.run", side_effect=old_client):
            result = service.backup()
        self.assertEqual(result["status"], "PARTIAL_OR_FAILED")
        self.assertEqual(result["results"][0]["status"], "BACKUP_FAILED")


if __name__ == "__main__":
    unittest.main()
