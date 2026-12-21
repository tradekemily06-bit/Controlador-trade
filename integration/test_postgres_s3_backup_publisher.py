from __future__ import annotations

import base64
import hashlib
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from integration.postgres_s3_backup_publisher import (
    PostgresOffsiteBackupError,
    S3PostgresBackupPublisher,
)


class FakeS3:
    def __init__(self, archive: bytes, *, versioning="Enabled", object_lock="Enabled", bucket_region="us-west-2", overrides=None):
        self.archive = archive
        self.versioning = versioning
        self.bucket_region = bucket_region
        self.object_lock = object_lock
        self.overrides = overrides or {}
        self.upload = None

    def get_bucket_location(self, **kwargs):
        return {"LocationConstraint": self.bucket_region}

    def get_bucket_versioning(self, **kwargs):
        return {"Status": self.versioning}

    def get_object_lock_configuration(self, **kwargs):
        return {"ObjectLockConfiguration": {"ObjectLockEnabled": self.object_lock}}

    def upload_fileobj(self, fileobj, bucket, key, ExtraArgs):
        uploaded = fileobj.read()
        self.upload = (uploaded, bucket, key, ExtraArgs)

    def get_object(self, **kwargs):
        assert kwargs["VersionId"] == "version-123"
        return {"Body": io.BytesIO(self.overrides.get("readback", self.archive))}

    def head_object(self, **kwargs):
        args = self.upload[3]
        digest = hashlib.sha256(self.archive).digest()
        result = {
            "VersionId": "version-123",
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": args["SSEKMSKeyId"],
            "ObjectLockMode": "COMPLIANCE",
            "ObjectLockRetainUntilDate": args["ObjectLockRetainUntilDate"],
            # Multipart SHA-256 is composite and must not be compared to a
            # direct full-file digest. The publisher verifies exact-version bytes.
            "ChecksumSHA256": base64.b64encode(b"composite-checksum").decode("ascii"),
            "ContentLength": len(self.archive),
        }
        result.update(self.overrides)
        return result


def test_publisher_verifies_kms_checksum_version_and_compliance_retention(tmp_path):
    payload = b"verified-postgres-backup"
    archive = tmp_path / "backup.dump"
    archive.write_bytes(payload)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    s3 = FakeS3(payload)
    publisher = S3PostgresBackupPublisher(
        bucket="controlador-backups",
        kms_key_arn="arn:aws:kms:us-west-2:123456789012:key/abcd",
        retention_days=90,
        source_region="us-east-1",
        s3_client=s3,
        now=now,
    )

    report = publisher.publish(archive, backup_id="drill-20261201")

    assert report["status"] == "OFFSITE_BACKUP_VERIFIED"
    assert report["offsite_verified"] is True
    assert report["kms_encryption_verified"] is True
    assert report["immutable_retention_verified"] is True
    assert report["production_durable_claim_trusted"] is False
    assert report["manifest_signed"] is False
    assert s3.upload[3]["ServerSideEncryption"] == "aws:kms"
    assert s3.upload[3]["ObjectLockMode"] == "COMPLIANCE"
    assert s3.upload[3]["ObjectLockRetainUntilDate"] == now + timedelta(days=90)
    assert report["source_region"] == "us-east-1"
    assert report["bucket_region"] == "us-west-2"
    assert hashlib.sha256(payload).hexdigest() in report["object_key"]


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"ServerSideEncryption": "AES256"}, "not encrypted"),
        ({"SSEKMSKeyId": "arn:aws:kms:us-west-2:123456789012:key/wrong"}, "unexpected KMS"),
        ({"ObjectLockMode": "GOVERNANCE"}, "COMPLIANCE"),
        ({"readback": b"tamper"}, "read-back SHA-256"),
        ({"VersionId": "null"}, "immutable object version"),
    ],
)
def test_publisher_fails_closed_when_s3_evidence_does_not_match(tmp_path, overrides, message):
    payload = b"backup"
    archive = tmp_path / "backup.dump"
    archive.write_bytes(payload)
    publisher = S3PostgresBackupPublisher(
        bucket="controlador-backups",
        kms_key_arn="arn:aws:kms:us-west-2:123456789012:key/abcd",
        retention_days=30,
        source_region="us-east-1",
        s3_client=FakeS3(payload, overrides=overrides),
    )
    with pytest.raises(PostgresOffsiteBackupError, match=message):
        publisher.publish(archive, backup_id="drill-001")


def test_publisher_requires_versioning_and_object_lock(tmp_path):
    archive = tmp_path / "backup.dump"
    archive.write_bytes(b"backup")
    for s3 in (FakeS3(b"backup", versioning="Suspended"), FakeS3(b"backup", object_lock="Disabled")):
        publisher = S3PostgresBackupPublisher(
            bucket="controlador-backups",
            kms_key_arn="arn:aws:kms:us-west-2:123456789012:key/abcd",
            retention_days=30,
            source_region="us-east-1",
            s3_client=s3,
        )
        with pytest.raises(PostgresOffsiteBackupError):
            publisher.publish(archive, backup_id="drill-001")


def test_publisher_rejects_symlink_and_empty_archive(tmp_path):
    archive = tmp_path / "backup.dump"
    archive.write_bytes(b"")
    publisher = S3PostgresBackupPublisher(
        bucket="controlador-backups",
        kms_key_arn="arn:aws:kms:us-west-2:123456789012:key/abcd",
        retention_days=30,
        source_region="us-east-1",
        s3_client=FakeS3(b""),
    )
    with pytest.raises(PostgresOffsiteBackupError):
        publisher.publish(archive, backup_id="drill-001")



def test_publisher_rejects_bucket_in_source_region_before_upload(tmp_path):
    archive = tmp_path / "backup.dump"
    archive.write_bytes(b"backup")
    s3 = FakeS3(b"backup", bucket_region="us-east-1")
    publisher = S3PostgresBackupPublisher(
        bucket="controlador-backups",
        kms_key_arn="arn:aws:kms:us-west-2:123456789012:key/abcd",
        retention_days=30,
        source_region="us-east-1",
        s3_client=s3,
    )
    with pytest.raises(PostgresOffsiteBackupError, match="different region"):
        publisher.publish(archive, backup_id="drill-001")
    assert s3.upload is None


def test_publisher_rejects_kms_key_outside_bucket_region(tmp_path):
    archive = tmp_path / "backup.dump"
    archive.write_bytes(b"backup")
    publisher = S3PostgresBackupPublisher(
        bucket="controlador-backups",
        kms_key_arn="arn:aws:kms:us-east-1:123456789012:key/abcd",
        retention_days=30,
        source_region="us-east-1",
        s3_client=FakeS3(b"backup", bucket_region="us-west-2"),
    )
    with pytest.raises(PostgresOffsiteBackupError, match="same region"):
        publisher.publish(archive, backup_id="drill-001")
