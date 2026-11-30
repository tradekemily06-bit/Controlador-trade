from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.encrypted_offsite_backup import EncryptedOffsiteBackupService


class MemoryObjectStore:
    def __init__(self):
        self.objects = {}
        self.metadata = {}

    def put_file(self, object_key, file_path, *, metadata, if_absent):
        if if_absent and object_key in self.objects:
            raise FileExistsError(object_key)
        self.objects[object_key] = Path(file_path).read_bytes()
        self.metadata[object_key] = dict(metadata)

    def download_file(self, object_key, file_path):
        Path(file_path).write_bytes(self.objects[object_key])


class TestKMS:
    def __init__(self):
        self.key = b"K" * 32

    def wrap_data_key(self, data_key):
        nonce = os.urandom(12)
        return "test-kms-key", nonce + AESGCM(self.key).encrypt(nonce, data_key, b"controlador-test")

    def unwrap_data_key(self, key_id, wrapped_key):
        if key_id != "test-kms-key":
            raise ValueError("unknown KMS key")
        nonce, ciphertext = wrapped_key[:12], wrapped_key[12:]
        return AESGCM(self.key).decrypt(nonce, ciphertext, b"controlador-test")


class OversizedObjectStore(MemoryObjectStore):
    def download_file(self, object_key, file_path):
        # Sparse file exercises the pre-parse size guard without allocating 8 GiB.
        with Path(file_path).open("wb") as output:
            output.truncate(8 * 1024 * 1024 * 1024 + 65536 + 29)


class EncryptedOffsiteBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source.sqlite3"
        import sqlite3
        with sqlite3.connect(self.source) as db:
            db.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT)")
            db.execute("INSERT INTO sample(value) VALUES ('protected')")
        self.store = MemoryObjectStore()
        self.kms = TestKMS()
        self.service = EncryptedOffsiteBackupService(
            self.store, self.kms, temporary_directory=self.root / "tmp"
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_encrypts_offsite_and_restores_only_to_verified_staging(self):
        receipt = self.service.backup_file(
            self.source, database_id="market_data", backup_id="nightly-001"
        )
        encrypted = self.store.objects[receipt.object_key]
        self.assertNotIn(b"protected", encrypted)
        artifact = self.service.restore_to_staging(
            receipt.object_key, staging_directory=self.root / "staging"
        )
        self.assertTrue(artifact.path.is_file())
        self.assertEqual(artifact.integrity_check, "ok")
        import sqlite3
        with sqlite3.connect(artifact.path) as db:
            self.assertEqual(db.execute("SELECT value FROM sample").fetchone()[0], "protected")
        self.assertFalse(artifact.live_database_modified)

    def test_postgresql_archive_uses_format_specific_restore_validator(self):
        archive = self.root / "database.dump"
        archive.write_bytes(b"PGDMP-test-archive")
        receipt = self.service.backup_file(
            archive,
            database_id="shared_postgres",
            backup_id="nightly-pg-001",
            backup_format="postgresql",
        )
        self.assertEqual(receipt.backup_format, "postgresql")
        self.assertEqual(
            self.store.metadata[receipt.object_key]["format"],
            "controlador-encrypted-postgresql-backup",
        )
        artifact = self.service.restore_to_staging(
            receipt.object_key,
            staging_directory=self.root / "pg-staging",
            backup_format="postgresql",
            integrity_validator=lambda path: (
                "ok" if path.read_bytes() == b"PGDMP-test-archive" else "invalid"
            ),
        )
        self.assertEqual(artifact.integrity_check, "ok")
        self.assertEqual(artifact.path.suffix, ".dump")
        self.assertEqual(artifact.path.read_bytes(), b"PGDMP-test-archive")
        self.assertFalse(artifact.live_database_modified)

    def test_refuses_remote_overwrite_and_removes_temporary_plaintext(self):
        self.service.backup_file(self.source, database_id="orders", backup_id="backup-1")
        with self.assertRaises(FileExistsError):
            self.service.backup_file(self.source, database_id="orders", backup_id="backup-1")
        self.assertFalse(list((self.root / "tmp").glob("*.ctbackup")))
        self.assertFalse(list((self.root / "tmp").glob("*.restore.sqlite3")))

    def test_tampered_ciphertext_fails_authentication_and_leaves_no_staged_file(self):
        receipt = self.service.backup_file(
            self.source, database_id="audit", backup_id="backup-2"
        )
        payload = bytearray(self.store.objects[receipt.object_key])
        payload[-1] ^= 0x01
        self.store.objects[receipt.object_key] = bytes(payload)
        staging = self.root / "staging"
        with self.assertRaises(Exception):
            self.service.restore_to_staging(receipt.object_key, staging_directory=staging)
        self.assertFalse(list(staging.glob("*.staged.sqlite3")))

    def test_rejects_oversized_download_before_parsing(self):
        oversized = EncryptedOffsiteBackupService(
            OversizedObjectStore(), self.kms, temporary_directory=self.root / "tmp"
        )
        with self.assertRaisesRegex(ValueError, "exceeds the 8 GiB safety limit"):
            oversized.restore_to_staging(
                "controlador/backups/market_data/oversized.ctbackup",
                staging_directory=self.root / "staging",
            )
        self.assertFalse(list((self.root / "staging").glob("*.staged.sqlite3")))

    def test_rejects_object_path_identity_mismatch(self):
        receipt = self.service.backup_file(
            self.source, database_id="market_data", backup_id="nightly-002"
        )
        alias = "controlador/backups/other_database/other_backup.ctbackup"
        self.store.objects[alias] = self.store.objects[receipt.object_key]
        staging = self.root / "staging"
        with self.assertRaisesRegex(ValueError, "does not match authenticated backup identity"):
            self.service.restore_to_staging(alias, staging_directory=staging)
        self.assertFalse(list(staging.glob("*.staged.sqlite3")))

    def test_rejects_unsafe_database_and_object_identifiers(self):
        with self.assertRaises(ValueError):
            self.service.backup_file(self.source, database_id="../outside", backup_id="b1")
        with self.assertRaises(ValueError):
            self.service.restore_to_staging(
                "controlador/backups/../../outside", staging_directory=self.root / "stage"
            )


if __name__ == "__main__":
    unittest.main()
