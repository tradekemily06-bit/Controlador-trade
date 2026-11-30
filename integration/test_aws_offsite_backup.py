from __future__ import annotations

import io
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.sqlite_backup_scheduler import SQLiteBackupScheduler
from integration.aws_offsite_backup import (
    AwsKmsBackupKeyManager,
    AwsS3BackupObjectStore,
    EncryptedSQLiteOffsiteBackupReplicator,
)


class FakeKms:
    def __init__(self):
        self.calls = []
        self.data_key = b"k" * 32

    def encrypt(self, **kwargs):
        self.calls.append(("encrypt", kwargs))
        return {"KeyId": "arn:aws:kms:sa-east-1:111122223333:key/test", "CiphertextBlob": b"wrapped-key"}

    def decrypt(self, **kwargs):
        self.calls.append(("decrypt", kwargs))
        return {"Plaintext": self.data_key}

    def describe_key(self, **kwargs):
        return {"KeyMetadata": {
            "KeyId": "key/test",
            "Arn": "arn:aws:kms:sa-east-1:111122223333:key/test",
            "KeyState": "Enabled",
            "KeyUsage": "ENCRYPT_DECRYPT",
            "KeySpec": "SYMMETRIC_DEFAULT",
        }}

    def get_key_rotation_status(self, **kwargs):
        return {"KeyRotationEnabled": True}


class FakeBody(io.BytesIO):
    pass


class FakeS3:
    def __init__(self):
        self.calls = []
        self.parts = {}
        self.object_bytes = b""

    def create_multipart_upload(self, **kwargs):
        self.calls.append(("create", kwargs))
        return {"UploadId": "upload-1"}

    def upload_part(self, **kwargs):
        self.calls.append(("part", kwargs))
        self.parts[kwargs["PartNumber"]] = kwargs["Body"]
        return {"ETag": f'"etag-{kwargs["PartNumber"]}"'}

    def complete_multipart_upload(self, **kwargs):
        self.calls.append(("complete", kwargs))
        self.object_bytes = b"".join(self.parts[index] for index in sorted(self.parts))
        return {"ETag": '"complete-etag"'}

    def abort_multipart_upload(self, **kwargs):
        self.calls.append(("abort", kwargs))

    def get_object(self, **kwargs):
        self.calls.append(("get", kwargs))
        return {"Body": FakeBody(self.object_bytes), "ContentLength": len(self.object_bytes)}

    def get_bucket_versioning(self, **kwargs):
        return {"Status": "Enabled"}

    def get_object_lock_configuration(self, **kwargs):
        return {"ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"}}

    def get_bucket_encryption(self, **kwargs):
        return {"ServerSideEncryptionConfiguration": {"Rules": [{
            "ApplyServerSideEncryptionByDefault": {
                "SSEAlgorithm": "aws:kms",
                "KMSMasterKeyID": "arn:aws:kms:sa-east-1:111122223333:key/test",
            }
        }]}}


class AwsBackupProviderTests(unittest.TestCase):
    def test_kms_wrap_and_unwrap_use_same_encryption_context_and_canonical_key_id(self):
        client = FakeKms()
        manager = AwsKmsBackupKeyManager("alias/controlador-backups", kms_client=client)
        key_id, wrapped = manager.wrap_data_key(b"k" * 32)
        restored = manager.unwrap_data_key(key_id, wrapped)
        self.assertEqual(key_id, "arn:aws:kms:sa-east-1:111122223333:key/test")
        self.assertEqual(wrapped, b"wrapped-key")
        self.assertEqual(restored, b"k" * 32)
        self.assertEqual(client.calls[0][1]["EncryptionContext"], client.calls[1][1]["EncryptionContext"])
        self.assertEqual(manager.readiness_report()["rotation_enabled"], True)

    def test_s3_upload_uses_compliance_object_lock_sse_kms_and_conditional_create(self):
        client = FakeS3()
        store = AwsS3BackupObjectStore(
            "controlador-backups",
            kms_key_id="arn:aws:kms:sa-east-1:111122223333:key/test",
            retention_days=90,
            s3_client=client,
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "backup.ctbackup"
            source.write_bytes(b"encrypted-backup-envelope")
            store.put_file(
                "controlador/backups/main-db/backup-001.ctbackup",
                source,
                metadata={"database_id": "main-db"},
                if_absent=True,
            )
            create = next(args for name, args in client.calls if name == "create")
            complete = next(args for name, args in client.calls if name == "complete")
            self.assertEqual(create["ServerSideEncryption"], "aws:kms")
            self.assertEqual(create["SSEKMSKeyId"], store.kms_key_id)
            self.assertEqual(create["ObjectLockMode"], "COMPLIANCE")
            self.assertGreater(create["ObjectLockRetainUntilDate"], datetime.now(timezone.utc))
            self.assertEqual(complete["IfNoneMatch"], "*")
            self.assertEqual(client.object_bytes, b"encrypted-backup-envelope")
            report = store.readiness_report()
            self.assertTrue(report["health_check_passed"])
            self.assertFalse(report["backup_restore_verified"])

    def test_s3_download_is_exclusive_and_streamed(self):
        client = FakeS3()
        client.object_bytes = b"restorable-envelope"
        store = AwsS3BackupObjectStore(
            "controlador-backups",
            kms_key_id="arn:aws:kms:sa-east-1:111122223333:key/test",
            retention_days=30,
            s3_client=client,
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "restore.ctbackup"
            store.download_file("controlador/backups/main-db/backup-002.ctbackup", destination)
            self.assertEqual(destination.read_bytes(), b"restorable-envelope")
            with self.assertRaises(FileExistsError):
                store.download_file("controlador/backups/main-db/backup-002.ctbackup", destination)

    def test_failed_conditional_upload_aborts_multipart(self):
        class FailingS3(FakeS3):
            def complete_multipart_upload(self, **kwargs):
                raise RuntimeError("conditional conflict")
        client = FailingS3()
        store = AwsS3BackupObjectStore(
            "controlador-backups",
            kms_key_id="arn:aws:kms:sa-east-1:111122223333:key/test",
            retention_days=30,
            s3_client=client,
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "backup.ctbackup"
            source.write_bytes(b"envelope")
            with self.assertRaisesRegex(RuntimeError, "conditional conflict"):
                store.put_file(
                    "controlador/backups/main-db/backup-003.ctbackup",
                    source,
                    metadata={},
                    if_absent=True,
                )
        self.assertTrue(any(name == "abort" for name, _ in client.calls))

    def test_provider_rejects_overwrite_and_out_of_namespace_keys(self):
        store = AwsS3BackupObjectStore(
            "controlador-backups",
            kms_key_id="arn:aws:kms:sa-east-1:111122223333:key/test",
            retention_days=30,
            s3_client=FakeS3(),
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "backup.ctbackup"
            source.write_bytes(b"envelope")
            with self.assertRaises(ValueError):
                store.put_file("controlador/backups/db/backup.ctbackup", source, metadata={}, if_absent=False)
            with self.assertRaises(ValueError):
                store.put_file("other/db/backup.ctbackup", source, metadata={}, if_absent=True)

    def test_offsite_replicator_uploads_only_completed_local_backups(self):
        class BackupService:
            def __init__(self):
                self.calls = []
            def backup_file(self, source, *, database_id, backup_id):
                self.calls.append((source, database_id, backup_id))
                return SimpleNamespace(
                    object_key=f"controlador/backups/{database_id}/{backup_id}.ctbackup",
                    plaintext_sha256="a" * 64,
                    plaintext_size=123,
                )
            def restore_to_staging(self, *args, **kwargs):
                raise AssertionError("restore drill is disabled for this test")

        backup_service = BackupService()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "prices-20261130T150000Z.sqlite3"
            source.write_bytes(b"sqlite-backup")
            replicator = EncryptedSQLiteOffsiteBackupReplicator(
                backup_service,
                backup_directories={"runtime_databases": directory},
                restore_drill_enabled=False,
            )
            result = replicator.backup({
                "runtime_databases": {
                    "results": [
                        {"id": "prices", "status": "BACKUP_CREATED", "filename": source.name},
                        {"id": "unused", "status": "NOT_INITIALIZED"},
                    ]
                }
            })
            self.assertEqual(result["status"], "SUCCESS")
            self.assertEqual(len(backup_service.calls), 1)
            self.assertEqual(backup_service.calls[0][1:], ("prices", "20261130T150000Z"))
            self.assertEqual(result["restore_drill"], "NOT_VERIFIED")

    def test_offsite_replicator_can_execute_staging_restore_drill(self):
        class BackupService:
            def backup_file(self, source, *, database_id, backup_id):
                return SimpleNamespace(
                    object_key="controlador/backups/prices/backup-001.ctbackup",
                    plaintext_sha256="b" * 64,
                    plaintext_size=10,
                )
            def restore_to_staging(self, object_key, *, staging_directory):
                path = Path(staging_directory) / "staged.sqlite3"
                path.write_bytes(b"staged")
                return SimpleNamespace(
                    path=path, integrity_check="ok", live_database_modified=False
                )

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "prices-backup-001.sqlite3"
            source.write_bytes(b"sqlite-backup")
            replicator = EncryptedSQLiteOffsiteBackupReplicator(
                BackupService(),
                backup_directories={"runtime_databases": directory},
                restore_drill_enabled=True,
            )
            result = replicator.backup({
                "runtime_databases": {
                    "results": [{"id": "prices", "status": "BACKUP_CREATED", "filename": source.name}]
                }
            })
            self.assertEqual(result["status"], "SUCCESS")
            self.assertEqual(result["restore_drill"], "PASSED")

    def test_scheduler_reports_offsite_failure_instead_of_local_only_success(self):
        class LocalBackup:
            def backup(self):
                return {"results": [{"id": "prices", "status": "BACKUP_CREATED"}]}
        class OffsiteBackup:
            def backup(self, components):
                self.components = components
                return {"status": "PARTIAL_OR_FAILED", "results": []}
        offsite = OffsiteBackup()
        scheduler = SQLiteBackupScheduler(
            LocalBackup(), offsite_backup_service=offsite, interval_seconds=3600
        )
        result = scheduler.run_once()
        self.assertEqual(result["last_status"], "PARTIAL_OR_FAILED")
        self.assertEqual(result["off_host_replication"], "CONFIGURED_NOT_VERIFIED")
        self.assertIn("runtime_databases", offsite.components)

    def test_environment_builder_fails_closed_without_cloud_configuration(self):
        from integration.aws_offsite_backup import build_aws_offsite_backup_service_from_environment
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "AWS offsite backup requires"):
                build_aws_offsite_backup_service_from_environment()


if __name__ == "__main__":
    unittest.main()
