from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.postgres_isolated_restore import (
    PostgresIsolatedRestoreError,
    restore_dump_to_isolated_database,
)


class PostgresIsolatedRestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.dump = self.root / "verified.dump"
        self.dump.write_bytes(b"PGDMP-test")
        self.service = self.root / "pg_service.conf"
        self.passfile = self.root / "pgpass"
        self.service.write_text(
            "[restore]\nhost=isolated.example\ndbname=restore_sandbox\nuser=restore\nsslmode=verify-full\n",
            encoding="utf-8",
        )
        self.passfile.write_text("isolated.example:5432:restore_sandbox:restore:secret\n", encoding="utf-8")
        os.chmod(self.service, 0o600)
        os.chmod(self.passfile, 0o600)

    def tearDown(self):
        self.temp.cleanup()

    def test_rejects_same_source_and_target_before_running_tools(self):
        with patch("core.postgres_isolated_restore.subprocess.run") as run:
            with self.assertRaises(PostgresIsolatedRestoreError):
                restore_dump_to_isolated_database(
                    self.dump, source_database_name="restore_sandbox",
                    target_service_name="restore", expected_target_database_name="restore_sandbox",
                    service_file=self.service, passfile=self.passfile,
                )
            run.assert_not_called()

    def test_rejects_invalid_archive_before_contacting_target(self):
        def fake_run(args, **kwargs):
            class Result:
                returncode = 1
                stdout = ""
                stderr = "not a valid archive"
            return Result()
        with patch("core.postgres_isolated_restore.subprocess.run", side_effect=fake_run) as run:
            with self.assertRaisesRegex(PostgresIsolatedRestoreError, "status 1"):
                restore_dump_to_isolated_database(
                    self.dump, source_database_name="production",
                    target_service_name="restore", expected_target_database_name="restore_sandbox",
                    service_file=self.service, passfile=self.passfile,
                )
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][0], "pg_restore")
            self.assertIn("--list", run.call_args.args[0])

    def test_rejects_nonempty_target_before_pg_restore(self):
        def fake_run(args, **kwargs):
            class Result:
                returncode = 0
                stdout = ""
            if args[0] == "pg_restore":
                Result.stdout = "Archive contents listed"
            else:
                Result.stdout = "restore_sandbox|2"
            return Result()
        with patch("core.postgres_isolated_restore.subprocess.run", side_effect=fake_run) as run:
            with self.assertRaisesRegex(PostgresIsolatedRestoreError, "not empty"):
                restore_dump_to_isolated_database(
                    self.dump, source_database_name="production",
                    target_service_name="restore", expected_target_database_name="restore_sandbox",
                    service_file=self.service, passfile=self.passfile,
                )
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[0].args[0][0], "pg_restore")
            self.assertIn("--list", run.call_args_list[0].args[0])
            self.assertEqual(run.call_args_list[1].args[0][0], "psql")


if __name__ == "__main__":
    unittest.main()
