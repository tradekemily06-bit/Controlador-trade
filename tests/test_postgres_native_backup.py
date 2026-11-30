from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.postgres_native_backup import PostgresBackupError, PostgresNativeBackup


class PostgresNativeBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.service_file = self.root / "pg_service.conf"
        self.passfile = self.root / "pgpass"
        self.service_file.write_text(
            "[backup]\nhost=db.example.test\ndbname=controlador\nuser=backup\nsslmode=verify-full\n",
            encoding="utf-8",
        )
        self.passfile.write_text("db.example.test:5432:controlador:backup:secret\n", encoding="utf-8")
        os.chmod(self.service_file, 0o600)
        os.chmod(self.passfile, 0o600)
        self.output = self.root / "backups"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _runner(self) -> PostgresNativeBackup:
        return PostgresNativeBackup(
            service_name="backup",
            service_file=self.service_file,
            passfile=self.passfile,
            output_directory=self.output,
            pg_dump="pg_dump-test",
            pg_restore="pg_restore-test",
            psql="psql-test",
        )

    def test_creates_custom_dump_and_manifest_without_overwrite(self) -> None:
        def fake_run(args, **kwargs):
            class Result:
                returncode = 0
                stdout = ""
            if args[0] == "psql-test":
                Result.stdout = "controlador|17.2"
            elif args[0] == "pg_dump-test" and "--version" in args:
                Result.stdout = "pg_dump (PostgreSQL) 17.2"
            elif args[0] == "pg_dump-test":
                kwargs["stdout"].write(b"PGDMP-test-archive")
            elif args[0] == "pg_restore-test":
                Result.stdout = "Archive created at 2026-11-30"
            return Result()

        with patch("core.postgres_native_backup.subprocess.run", side_effect=fake_run):
            artifact = self._runner().create_dump(database_id="primary", backup_id="nightly-001")

        self.assertTrue(artifact.path.is_file())
        self.assertTrue(artifact.manifest_path.is_file())
        manifest = json.loads(artifact.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["format"], "postgresql-custom-dump")
        self.assertEqual(manifest["database_name"], "controlador")
        self.assertEqual(manifest["encrypted"], False)
        self.assertEqual(manifest["offsite"], False)
        self.assertEqual(manifest["restore_drill"], "NOT_RUN")
        self.assertEqual(artifact.size_bytes, len(b"PGDMP-test-archive"))
        with self.assertRaises(FileExistsError):
            with patch("core.postgres_native_backup.subprocess.run", side_effect=fake_run):
                self._runner().create_dump(database_id="primary", backup_id="nightly-001")

    def test_rejects_service_without_full_tls_verification(self) -> None:
        self.service_file.write_text(
            "[backup]\nhost=db.example.test\ndbname=controlador\nuser=backup\nsslmode=require\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(PostgresBackupError, "verify-full"):
            self._runner().create_dump(database_id="primary", backup_id="nightly-002")

    def test_rejects_group_or_world_readable_secret_files(self) -> None:
        os.chmod(self.passfile, 0o644)
        with self.assertRaisesRegex(PostgresBackupError, "permissions"):
            self._runner().create_dump(database_id="primary", backup_id="nightly-003")


if __name__ == "__main__":
    unittest.main()
