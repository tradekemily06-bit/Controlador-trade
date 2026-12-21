from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


_SAFE_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_SAFE_BACKUP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")


class PostgresOffsiteBackupError(RuntimeError):
    """Raised when encrypted immutable off-site backup cannot be verified."""


class S3PostgresBackupPublisher:
    """Operator-invoked S3 publisher; obtains credentials only from AWS role chain.

    This component never creates credentials, signs durability manifests, or
    declares the source database production-durable. The caller must supply an
    already completed local pg_dump artifact and an explicit retention period.
    """

    def __init__(
        self,
        *,
        bucket: str,
        kms_key_arn: str,
        retention_days: int,
        source_region: str,
        s3_client: Any | None = None,
        now: datetime | None = None,
    ) -> None:
        if not isinstance(bucket, str) or not _SAFE_BUCKET.fullmatch(bucket):
            raise ValueError("a valid S3 bucket name is required")
        if not isinstance(kms_key_arn, str) or not kms_key_arn.startswith("arn:") or ":kms:" not in kms_key_arn:
            raise ValueError("a full AWS KMS key ARN is required")
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or not 1 <= retention_days <= 3650:
            raise ValueError("retention_days must be between 1 and 3650")
        if not isinstance(source_region, str) or not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d+", source_region.strip()):
            raise ValueError("a valid PostgreSQL source AWS region is required")
        if s3_client is None:
            try:
                import boto3
            except ImportError as exc:
                raise PostgresOffsiteBackupError("boto3 is required for S3 backup publishing") from exc
            s3_client = boto3.client("s3")
        self.bucket = bucket
        self.kms_key_arn = kms_key_arn
        self.retention_days = retention_days
        self.source_region = source_region.strip().lower()
        self.s3 = s3_client
        self.now = now or datetime.now(timezone.utc)

    def publish(self, archive_path: str | Path, *, backup_id: str) -> dict[str, Any]:
        if not isinstance(backup_id, str) or not _SAFE_BACKUP_ID.fullmatch(backup_id):
            raise ValueError("backup_id must be a safe 1-63 character identifier")
        path = Path(archive_path).expanduser()
        nofollow = getattr(os, "O_NOFOLLOW", None)
        if nofollow is None:
            raise PostgresOffsiteBackupError("platform cannot safely open backup archives without following symlinks")
        try:
            archive_fd = os.open(
                path,
                os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0),
            )
        except OSError as exc:
            raise PostgresOffsiteBackupError("backup archive cannot be opened as a trusted regular file") from exc
        try:
            archive_stat = os.fstat(archive_fd)
            if not os.path.isfile(path) or not __import__("stat").S_ISREG(archive_stat.st_mode) or archive_stat.st_size <= 0:
                raise PostgresOffsiteBackupError("backup archive must be a regular non-empty file")
            archive_size = archive_stat.st_size
            stream = os.fdopen(archive_fd, "rb")
            archive_fd = -1
        finally:
            if archive_fd >= 0:
                os.close(archive_fd)
        digest = hashlib.sha256()
        with stream:
            while chunk := stream.read(8 * 1024 * 1024):
                digest.update(chunk)
            checksum_hex = digest.hexdigest()
            stream.seek(0)
        # Content-addressed keys prevent two different artifacts using the same
        # backup_id/name from racing on one mutable S3 key. Identical bytes may
        # create multiple versions, but every version at this key has this digest.
        object_key = f"postgresql/{backup_id}/{checksum_hex}/{path.name}"
        retain_until = self.now.astimezone(timezone.utc) + timedelta(days=self.retention_days)

        try:
            location = self.s3.get_bucket_location(Bucket=self.bucket)
            bucket_region = location.get("LocationConstraint") or "us-east-1"
            if bucket_region == "EU":
                bucket_region = "eu-west-1"
            if not isinstance(bucket_region, str) or not bucket_region.strip():
                raise PostgresOffsiteBackupError("S3 bucket region could not be verified")
            bucket_region = bucket_region.strip().lower()
            if bucket_region == self.source_region:
                raise PostgresOffsiteBackupError("S3 backup bucket must be in a different region from the PostgreSQL source")
            kms_region = self.kms_key_arn.split(":")[3] if len(self.kms_key_arn.split(":")) > 3 else ""
            if kms_region.lower() != bucket_region:
                raise PostgresOffsiteBackupError("SSE-KMS key must be in the same region as the S3 bucket")

            versioning = self.s3.get_bucket_versioning(Bucket=self.bucket)
            if versioning.get("Status") != "Enabled":
                raise PostgresOffsiteBackupError("S3 bucket versioning is not enabled")
            lock = self.s3.get_object_lock_configuration(Bucket=self.bucket)
            lock_config = lock.get("ObjectLockConfiguration", {})
            if lock_config.get("ObjectLockEnabled") != "Enabled":
                raise PostgresOffsiteBackupError("S3 Object Lock is not enabled on the bucket")

            upload_fd = os.open(
                path,
                os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0),
            )
            try:
                upload_stat = os.fstat(upload_fd)
                if (
                    not __import__("stat").S_ISREG(upload_stat.st_mode)
                    or upload_stat.st_dev != archive_stat.st_dev
                    or upload_stat.st_ino != archive_stat.st_ino
                    or upload_stat.st_size != archive_size
                ):
                    raise PostgresOffsiteBackupError("backup archive changed after checksum verification")
                with os.fdopen(upload_fd, "rb") as upload_stream:
                    upload_fd = -1
                    self.s3.upload_fileobj(
                        upload_stream,
                        self.bucket,
                        object_key,
                        ExtraArgs={
                            "ServerSideEncryption": "aws:kms",
                            "SSEKMSKeyId": self.kms_key_arn,
                            "ObjectLockMode": "COMPLIANCE",
                            "ObjectLockRetainUntilDate": retain_until,
                            "ChecksumAlgorithm": "SHA256",
                            "Metadata": {"sha256": checksum_hex, "backup-id": backup_id},
                        },
                    )
            finally:
                if upload_fd >= 0:
                    os.close(upload_fd)
            head = self.s3.head_object(
                Bucket=self.bucket,
                Key=object_key,
                ChecksumMode="ENABLED",
            )
            version_id = head.get("VersionId")
            if not version_id or version_id == "null":
                raise PostgresOffsiteBackupError("uploaded backup has no immutable object version")
            if head.get("ServerSideEncryption") != "aws:kms":
                raise PostgresOffsiteBackupError("uploaded backup is not encrypted with AWS KMS")
            if head.get("SSEKMSKeyId") != self.kms_key_arn:
                raise PostgresOffsiteBackupError("uploaded backup uses an unexpected KMS key")
            if head.get("ObjectLockMode") != "COMPLIANCE":
                raise PostgresOffsiteBackupError("uploaded backup does not have COMPLIANCE retention")
            actual_retention = head.get("ObjectLockRetainUntilDate")
            if not actual_retention or actual_retention.astimezone(timezone.utc) < retain_until:
                raise PostgresOffsiteBackupError("uploaded backup retention is shorter than requested")
            if head.get("ContentLength") != archive_size:
                raise PostgresOffsiteBackupError("S3 object size does not match the local backup archive")

            # SHA-256 on multipart S3 objects is a composite checksum, not the
            # full-file digest. Read back this exact immutable version and hash
            # its bytes locally instead of comparing unlike checksum formats.
            downloaded = self.s3.get_object(
                Bucket=self.bucket,
                Key=object_key,
                VersionId=version_id,
            )
            body = downloaded.get("Body")
            if body is None or not callable(getattr(body, "read", None)):
                raise PostgresOffsiteBackupError("S3 version read-back returned no readable body")
            readback_digest = hashlib.sha256()
            readback_size = 0
            try:
                while chunk := body.read(8 * 1024 * 1024):
                    readback_digest.update(chunk)
                    readback_size += len(chunk)
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
            if readback_size != archive_size:
                raise PostgresOffsiteBackupError("S3 version read-back size does not match the local backup archive")
            if readback_digest.hexdigest() != checksum_hex:
                raise PostgresOffsiteBackupError("S3 version read-back SHA-256 does not match the local backup archive")
        except PostgresOffsiteBackupError:
            raise
        except Exception as exc:
            # SDK errors may contain account/bucket details; keep the public error sanitized.
            raise PostgresOffsiteBackupError(f"S3 backup publication failed ({type(exc).__name__})") from exc

        return {
            "status": "OFFSITE_BACKUP_VERIFIED",
            "provider": "AWS_S3",
            "bucket": self.bucket,
            "object_key": object_key,
            "version_id": version_id,
            "source_region": self.source_region,
            "bucket_region": bucket_region,
            "object_ref": f"s3://{self.bucket}/{object_key}?versionId={version_id}",
            "backup_sha256": checksum_hex,
            "backup_size": archive_size,
            "kms_key_ref": self.kms_key_arn,
            "server_side_encryption": "aws:kms",
            "object_lock_mode": "COMPLIANCE",
            "retention_until": actual_retention.astimezone(timezone.utc).isoformat(),
            "offsite_verified": True,
            "kms_encryption_verified": True,
            "immutable_retention_verified": True,
            "production_durable_claim_trusted": False,
            "manifest_signed": False,
        }
