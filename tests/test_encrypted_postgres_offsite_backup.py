from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.encrypted_postgres_offsite_backup import EncryptedPostgresOffsiteBackupService


class MemoryKeyManager:
    def __init__(self):
        self.keys = {}

    def wrap_data_key(self, key):
        token = hashlib.sha256(key).digest()
        self.keys[token] = key
        return "test-kms-key", token

    def unwrap_data_key(self, key_id, token):
        return self.keys[token]


class MemoryObjectStore:
    def __init__(self):
        self.objects = {}

    def put_file(self, key, path, *, metadata, if_absent):
        if key in self.objects:
            raise FileExistsError(key)
        self.objects[key] = path.read_bytes()

    def download_file(self, key, path):
        if path.exists():
            raise FileExistsError(path)
        path.write_bytes(self.objects[key])


class EncryptedPostgresOffsiteTests(unittest.TestCase):
    def test_encrypts_and_restores_archive_without_database_side_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.dump"
            source.write_bytes(b"PGDMP-fixture-archive")
            store, keys = MemoryObjectStore(), MemoryKeyManager()
            service = EncryptedPostgresOffsiteBackupService(store, keys, pg_restore="pg_restore-test")
            receipt = service.backup_file(source, database_id="main", backup_id="nightly-1")
            self.assertNotIn(b"PGDMP-fixture-archive", store.objects[receipt.object_key])
            def fake_run(args, **kwargs):
                class Result:
                    returncode = 0
                    stdout = "Archive listing"
                return Result()
            with patch("subprocess.run", side_effect=fake_run):
                restored = service.restore_to_staging(
                    receipt.object_key, staging_directory=root / "staging"
                )
            self.assertEqual(restored.path.read_bytes(), source.read_bytes())
            self.assertTrue(restored.archive_list_verified)
            self.assertFalse(restored.live_database_modified)
            self.assertEqual(restored.plaintext_sha256, hashlib.sha256(source.read_bytes()).hexdigest())

    def test_rejects_authenticated_path_identity_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.dump"
            source.write_bytes(b"PGDMP-fixture")
            store, keys = MemoryObjectStore(), MemoryKeyManager()
            service = EncryptedPostgresOffsiteBackupService(store, keys)
            receipt = service.backup_file(source, database_id="main", backup_id="backup-1")
            with self.assertRaises(ValueError):
                service.restore_to_staging(
                    "controlador/backups/other/backup-1.ctbackup",
                    staging_directory=root / "staging",
                )


if __name__ == "__main__":
    unittest.main()
