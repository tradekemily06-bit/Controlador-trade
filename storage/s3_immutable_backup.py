from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any


@dataclass(frozen=True)
class ImmutableBackupReceipt:
    bucket: str
    key: str
    version_id: str
    sha256: str
    retain_until: datetime
    kms_key_id: str


class S3ImmutableBackupStore:
    """Write and verify versioned S3 backups under Compliance Object Lock + SSE-KMS."""

    def __init__(
        self,
        *,
        bucket: str,
        kms_key_id: str,
        s3_client=None,
        kms_client=None,
    ) -> None:
        if not isinstance(bucket, str) or not bucket.strip():
            raise ValueError("bucket is required")
        if not isinstance(kms_key_id, str) or not kms_key_id.strip():
            raise ValueError("kms_key_id is required")
        self.bucket = bucket.strip()
        self.kms_key_id = kms_key_id.strip()
        if s3_client is None or kms_client is None:
            try:
                import boto3
            except ImportError as exc:  # pragma: no cover - deployment extra
                raise RuntimeError("Install requirements-backup.txt to use S3/KMS backups") from exc
            if s3_client is None:
                s3_client = boto3.client("s3")
            if kms_client is None:
                kms_client = boto3.client("kms")
        self.s3 = s3_client
        self.kms = kms_client

    def _verify_bucket_and_key(self) -> None:
        key = self.kms.describe_key(KeyId=self.kms_key_id)["KeyMetadata"]
        if key.get("KeyState") != "Enabled" or key.get("KeyUsage") != "ENCRYPT_DECRYPT":
            raise RuntimeError("KMS key must be enabled for encryption and decryption")
        if key.get("KeySpec") != "SYMMETRIC_DEFAULT":
            raise RuntimeError("KMS key must be symmetric")
        if key.get("KeyManager") != "CUSTOMER":
            raise RuntimeError("KMS key must be customer-managed")

        versioning = self.s3.get_bucket_versioning(Bucket=self.bucket)
        if versioning.get("Status") != "Enabled":
            raise RuntimeError("S3 bucket versioning must be Enabled")

        lock = self.s3.get_object_lock_configuration(Bucket=self.bucket)
        config = lock.get("ObjectLockConfiguration", {})
        if config.get("ObjectLockEnabled") != "Enabled":
            raise RuntimeError("S3 Object Lock must be enabled on the bucket")

    @staticmethod
    def _bytes(content: bytes) -> bytes:
        if not isinstance(content, bytes) or not content:
            raise ValueError("backup content must be non-empty bytes")
        return content

    def put_backup(self, *, key: str, content: bytes, retention_days: int = 90) -> ImmutableBackupReceipt:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must be a non-empty relative object key")
        normalized_key = key.strip()
        if normalized_key.startswith("/"):
            raise ValueError("key must be a non-empty relative object key")
        if not isinstance(retention_days, int) or isinstance(retention_days, bool) or not 1 <= retention_days <= 3650:
            raise ValueError("retention_days must be between 1 and 3650")
        data = self._bytes(content)
        self._verify_bucket_and_key()
        digest = hashlib.sha256(data).hexdigest()
        retain_until = datetime.now(timezone.utc) + timedelta(days=retention_days)

        response = self.s3.put_object(
            Bucket=self.bucket,
            Key=normalized_key,
            Body=data,
            ContentType="application/zip",
            Metadata={"sha256": digest},
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=self.kms_key_id,
            ObjectLockMode="COMPLIANCE",
            ObjectLockRetainUntilDate=retain_until,
        )
        version_id = response.get("VersionId")
        if not isinstance(version_id, str) or not version_id:
            raise RuntimeError("S3 did not return a version ID; immutable backup cannot be confirmed")

        head = self.s3.head_object(Bucket=self.bucket, Key=key.strip(), VersionId=version_id)
        actual_retain = head.get("ObjectLockRetainUntilDate")
        actual_retain = actual_retain.astimezone(timezone.utc) if actual_retain else None
        if (
            head.get("ObjectLockMode") != "COMPLIANCE"
            or actual_retain is None
            or actual_retain < retain_until - timedelta(seconds=5)
            or head.get("ServerSideEncryption") != "aws:kms"
            or head.get("SSEKMSKeyId") != self.kms_key_id
            or head.get("Metadata", {}).get("sha256") != digest
        ):
            raise RuntimeError("S3 backup read-back did not verify Object Lock, KMS encryption, and SHA-256 metadata")

        return ImmutableBackupReceipt(
            bucket=self.bucket,
            key=normalized_key,
            version_id=version_id,
            sha256=digest,
            retain_until=actual_retain,
            kms_key_id=self.kms_key_id,
        )

    def read_backup(self, receipt: ImmutableBackupReceipt) -> bytes:
        if not isinstance(receipt, ImmutableBackupReceipt) or receipt.bucket != self.bucket:
            raise ValueError("backup receipt does not belong to this store")
        response = self.s3.get_object(
            Bucket=receipt.bucket,
            Key=receipt.key,
            VersionId=receipt.version_id,
        )
        content = response["Body"].read()
        digest = hashlib.sha256(content).hexdigest()
        if digest != receipt.sha256:
            raise RuntimeError("downloaded backup SHA-256 does not match the verified receipt")
        return content
