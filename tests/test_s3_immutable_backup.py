from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest

from storage.s3_immutable_backup import S3ImmutableBackupStore


class FakeKMS:
    def __init__(self, metadata=None):
        self.metadata = metadata or {
            "KeyState": "Enabled", "KeyUsage": "ENCRYPT_DECRYPT",
            "KeySpec": "SYMMETRIC_DEFAULT", "KeyManager": "CUSTOMER",
        }

    def describe_key(self, **kwargs):
        return {"KeyMetadata": self.metadata}


class FakeS3:
    def __init__(self):
        self.content = b""
        self.digest = ""
        self.retain_until = None
        self.kwargs = None

    def get_bucket_versioning(self, **kwargs):
        return {"Status": "Enabled"}

    def get_object_lock_configuration(self, **kwargs):
        return {"ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"}}

    def put_object(self, **kwargs):
        self.kwargs = kwargs
        self.content = kwargs["Body"]
        self.digest = kwargs["Metadata"]["sha256"]
        self.retain_until = kwargs["ObjectLockRetainUntilDate"]
        return {"VersionId": "version-1"}

    def head_object(self, **kwargs):
        return {
            "ObjectLockMode": "COMPLIANCE",
            "ObjectLockRetainUntilDate": self.retain_until,
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": "arn:aws:kms:region:account:key/test",
            "Metadata": {"sha256": self.digest},
        }

    def get_object(self, **kwargs):
        return {"Body": BytesIO(self.content)}


def make_store(s3=None, kms=None):
    return S3ImmutableBackupStore(
        bucket="controlador-backups",
        kms_key_id="arn:aws:kms:region:account:key/test",
        s3_client=s3 or FakeS3(),
        kms_client=kms or FakeKMS(),
    )


def test_backup_is_written_with_compliance_lock_and_kms_and_read_back():
    s3 = FakeS3()
    store = make_store(s3)
    content = b"verified-backup"

    receipt = store.put_backup(key="runtime/backup.zip", content=content, retention_days=30)

    assert receipt.version_id == "version-1"
    assert receipt.sha256 == hashlib.sha256(content).hexdigest()
    assert s3.kwargs["ObjectLockMode"] == "COMPLIANCE"
    assert s3.kwargs["ServerSideEncryption"] == "aws:kms"
    assert store.read_backup(receipt) == content


def test_bucket_without_versioning_or_object_lock_is_rejected():
    class UnsafeS3(FakeS3):
        def get_bucket_versioning(self, **kwargs):
            return {"Status": "Suspended"}

    with pytest.raises(RuntimeError, match="versioning"):
        make_store(UnsafeS3()).put_backup(key="backup.zip", content=b"x")


def test_disabled_or_non_symmetric_kms_key_is_rejected():
    kms = FakeKMS({"KeyState": "Disabled", "KeyUsage": "ENCRYPT_DECRYPT", "KeySpec": "SYMMETRIC_DEFAULT", "KeyManager": "CUSTOMER"})
    with pytest.raises(RuntimeError, match="enabled"):
        make_store(kms=kms).put_backup(key="backup.zip", content=b"x")


def test_unverified_s3_readback_is_rejected():
    class BadReadbackS3(FakeS3):
        def head_object(self, **kwargs):
            result = super().head_object(**kwargs)
            result["ObjectLockMode"] = "GOVERNANCE"
            return result

    with pytest.raises(RuntimeError, match="did not verify"):
        make_store(BadReadbackS3()).put_backup(key="backup.zip", content=b"x")


def test_download_hash_mismatch_is_rejected():
    s3 = FakeS3()
    store = make_store(s3)
    receipt = store.put_backup(key="backup.zip", content=b"original")
    s3.content = b"tampered"
    with pytest.raises(RuntimeError, match="SHA-256"):
        store.read_backup(receipt)


def test_invalid_retention_and_empty_backup_are_rejected():
    store = make_store()
    with pytest.raises(ValueError):
        store.put_backup(key="backup.zip", content=b"x", retention_days=0)
    with pytest.raises(ValueError):
        store.put_backup(key="backup.zip", content=b"")
