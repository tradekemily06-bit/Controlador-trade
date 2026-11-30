from __future__ import annotations

import os
import re
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.encrypted_offsite_backup import EncryptedOffsiteBackupService


_MAX_ENVELOPE_BYTES = 8 * 1024 * 1024 * 1024 + 64 * 1024 + 128
_DEFAULT_PART_SIZE = 8 * 1024 * 1024
_OBJECT_KEY = re.compile(r"^controlador/backups/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.ctbackup$")

_KMS_ENCRYPTION_CONTEXT = {
    "application": "Controlador-trade",
    "purpose": "offsite-backup-data-key",
    "format": "controlador-encrypted-sqlite-backup-v1",
}


class AwsKmsBackupKeyManager:
    """AWS KMS envelope-key adapter using ambient IAM credentials only."""

    def __init__(self, key_id: str, *, kms_client: Any | None = None, region_name: str | None = None, encryption_context: dict[str, str] | None = None) -> None:
        if not isinstance(key_id, str) or not key_id.strip():
            raise ValueError("AWS KMS key ID or ARN is required")
        self.key_id = key_id.strip()
        self.encryption_context = dict(encryption_context or _KMS_ENCRYPTION_CONTEXT)
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in self.encryption_context.items()):
            raise ValueError("KMS encryption context must contain text keys and values")
        if kms_client is None:
            try:
                import boto3
            except ImportError as exc:
                raise RuntimeError("boto3 is required for AWS KMS backup support") from exc
            kms_client = boto3.client("kms", region_name=region_name)
        self.client = kms_client

    def wrap_data_key(self, data_key: bytes) -> tuple[str, bytes]:
        if not isinstance(data_key, bytes) or len(data_key) != 32:
            raise ValueError("AES-256 data key must be exactly 32 bytes")
        response = self.client.encrypt(
            KeyId=self.key_id,
            Plaintext=data_key,
            EncryptionContext=dict(self.encryption_context),
        )
        key_id = response.get("KeyId")
        ciphertext = response.get("CiphertextBlob")
        if not isinstance(key_id, str) or not key_id.strip():
            raise RuntimeError("AWS KMS did not return a canonical key ID")
        if not isinstance(ciphertext, bytes) or not ciphertext:
            raise RuntimeError("AWS KMS did not return an encrypted data key")
        return key_id, ciphertext

    def unwrap_data_key(self, key_id: str, wrapped_key: bytes) -> bytes:
        if not isinstance(key_id, str) or not key_id.strip():
            raise ValueError("backup KMS key ID is required")
        if not isinstance(wrapped_key, bytes) or not wrapped_key:
            raise ValueError("wrapped data key is required")
        response = self.client.decrypt(
            KeyId=key_id,
            CiphertextBlob=wrapped_key,
            EncryptionContext=dict(self.encryption_context),
        )
        plaintext = response.get("Plaintext")
        if not isinstance(plaintext, bytes) or len(plaintext) != 32:
            raise RuntimeError("AWS KMS returned an invalid AES-256 data key")
        return plaintext

    def readiness_report(self) -> dict[str, Any]:
        metadata = self.client.describe_key(KeyId=self.key_id)["KeyMetadata"]
        rotation = self.client.get_key_rotation_status(KeyId=metadata["KeyId"])
        enabled = (
            metadata.get("KeyState") == "Enabled"
            and metadata.get("KeyUsage") == "ENCRYPT_DECRYPT"
            and metadata.get("KeySpec") == "SYMMETRIC_DEFAULT"
        )
        return {
            "provider": "AWS_KMS",
            "key_id": metadata.get("Arn") or metadata.get("KeyId"),
            "key_enabled": enabled,
            "rotation_enabled": rotation.get("KeyRotationEnabled") is True,
            "health_check_passed": enabled,
            "key_rotation_verified": rotation.get("KeyRotationEnabled") is True,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "evidence_ref": f"kms:{metadata.get('Arn') or metadata.get('KeyId')}",
            "production_durable_claim_trusted": False,
        }


class AwsS3BackupObjectStore:
    """S3 immutable multipart object store with conditional creation and Object Lock."""

    def __init__(
        self,
        bucket: str,
        *,
        kms_key_id: str,
        retention_days: int,
        s3_client: Any | None = None,
        region_name: str | None = None,
        part_size_bytes: int = _DEFAULT_PART_SIZE,
    ) -> None:
        if not isinstance(bucket, str) or not bucket.strip():
            raise ValueError("S3 bucket is required")
        if not isinstance(kms_key_id, str) or not kms_key_id.strip():
            raise ValueError("S3 SSE-KMS key ID is required")
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or not 1 <= retention_days <= 3650:
            raise ValueError("Object Lock retention must be between 1 and 3650 days")
        if isinstance(part_size_bytes, bool) or not isinstance(part_size_bytes, int) or not 5 * 1024 * 1024 <= part_size_bytes <= 128 * 1024 * 1024:
            raise ValueError("S3 multipart part size must be between 5 and 128 MiB")
        if s3_client is None:
            try:
                import boto3
            except ImportError as exc:
                raise RuntimeError("boto3 is required for AWS S3 backup support") from exc
            s3_client = boto3.client("s3", region_name=region_name)
        self.bucket = bucket.strip()
        self.kms_key_id = kms_key_id.strip()
        self.retention_days = retention_days
        self.client = s3_client
        self.part_size_bytes = part_size_bytes

    @staticmethod
    def _validate_key(object_key: str) -> str:
        if not isinstance(object_key, str) or not _OBJECT_KEY.fullmatch(object_key):
            raise ValueError("object key is outside the authorized backup namespace")
        return object_key

    def put_file(
        self,
        object_key: str,
        file_path: Path,
        *,
        metadata: dict[str, str],
        if_absent: bool,
    ) -> None:
        key = self._validate_key(object_key)
        if if_absent is not True:
            raise ValueError("AWS backup objects must be created conditionally and never overwritten")
        if not isinstance(file_path, Path) or file_path.is_symlink() or not file_path.is_file():
            raise ValueError("backup upload must be a regular non-symlink file")
        size = file_path.stat().st_size
        if not 0 < size <= _MAX_ENVELOPE_BYTES:
            raise ValueError("backup envelope size is outside the supported range")
        if not isinstance(metadata, dict) or any(
            not isinstance(name, str) or not isinstance(value, str)
            for name, value in metadata.items()
        ):
            raise ValueError("S3 metadata must contain text keys and values")

        retain_until = datetime.now(timezone.utc) + timedelta(days=self.retention_days)
        created = self.client.create_multipart_upload(
            Bucket=self.bucket,
            Key=key,
            Metadata=dict(metadata),
            ContentType="application/vnd.controlador.encrypted-backup",
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=self.kms_key_id,
            ObjectLockMode="COMPLIANCE",
            ObjectLockRetainUntilDate=retain_until,
        )
        upload_id = created.get("UploadId")
        if not isinstance(upload_id, str) or not upload_id:
            raise RuntimeError("S3 did not return a multipart upload ID")
        parts: list[dict[str, Any]] = []
        try:
            with file_path.open("rb") as source:
                part_number = 1
                while chunk := source.read(self.part_size_bytes):
                    response = self.client.upload_part(
                        Bucket=self.bucket,
                        Key=key,
                        UploadId=upload_id,
                        PartNumber=part_number,
                        Body=chunk,
                    )
                    etag = response.get("ETag")
                    if not isinstance(etag, str) or not etag:
                        raise RuntimeError("S3 did not return a multipart ETag")
                    parts.append({"PartNumber": part_number, "ETag": etag})
                    part_number += 1
            if not parts:
                raise ValueError("backup envelope is empty")
            self.client.complete_multipart_upload(
                Bucket=self.bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
                IfNoneMatch="*",
            )
        except Exception:
            try:
                self.client.abort_multipart_upload(
                    Bucket=self.bucket, Key=key, UploadId=upload_id
                )
            except Exception:
                pass
            raise

    def download_file(self, object_key: str, file_path: Path) -> None:
        key = self._validate_key(object_key)
        if not isinstance(file_path, Path):
            raise ValueError("download destination must be a Path")
        if file_path.exists() or file_path.is_symlink():
            raise FileExistsError("download destination already exists")
        file_path.parent.mkdir(parents=True, exist_ok=True)
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        content_length = response.get("ContentLength")
        if (
            isinstance(content_length, bool)
            or not isinstance(content_length, int)
            or not 0 < content_length <= _MAX_ENVELOPE_BYTES
        ):
            raise ValueError("S3 backup object size is outside the supported range")
        body = response.get("Body")
        if body is None or not callable(getattr(body, "read", None)):
            raise RuntimeError("S3 returned no readable object body")
        descriptor = os.open(
            file_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            stat.S_IRUSR | stat.S_IWUSR,
        )
        written = 0
        try:
            with os.fdopen(descriptor, "wb") as destination:
                while chunk := body.read(8 * 1024 * 1024):
                    written += len(chunk)
                    if written > content_length or written > _MAX_ENVELOPE_BYTES:
                        raise ValueError("S3 object stream exceeded its declared size")
                    destination.write(chunk)
                destination.flush()
                os.fsync(destination.fileno())
            if written != content_length:
                raise ValueError("S3 object stream was truncated")
        except Exception:
            file_path.unlink(missing_ok=True)
            raise
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()

    def readiness_report(self) -> dict[str, Any]:
        versioning = self.client.get_bucket_versioning(Bucket=self.bucket)
        lock = self.client.get_object_lock_configuration(Bucket=self.bucket)
        encryption = self.client.get_bucket_encryption(Bucket=self.bucket)
        object_lock_enabled = lock.get("ObjectLockConfiguration", {}).get("ObjectLockEnabled") == "Enabled"
        versioning_enabled = versioning.get("Status") == "Enabled"
        rules = encryption.get("ServerSideEncryptionConfiguration", {}).get("Rules", [])
        sse_kms = any(
            rule.get("ApplyServerSideEncryptionByDefault", {}).get("SSEAlgorithm") == "aws:kms"
            and rule.get("ApplyServerSideEncryptionByDefault", {}).get("KMSMasterKeyID") == self.kms_key_id
            for rule in rules if isinstance(rule, dict)
        )
        return {
            "provider": "AWS_S3_OBJECT_LOCK",
            "bucket": self.bucket,
            "health_check_passed": bool(versioning_enabled and object_lock_enabled and sse_kms),
            "versioning_enabled": versioning_enabled,
            "object_lock_enabled": object_lock_enabled,
            "default_sse_kms_matches": sse_kms,
            "conditional_create_supported": True,
            "retention_mode": "COMPLIANCE",
            "retention_days": self.retention_days,
            "tenant_isolation_verified": False,
            "atomicity_verified": True,
            "backup_restore_verified": False,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "evidence_ref": f"s3://{self.bucket}/controlador/backups/",
            "production_durable_claim_trusted": False,
        }


class EncryptedSQLiteOffsiteBackupReplicator:
    """Replicate completed local SQLite backups to encrypted immutable offsite storage."""

    def __init__(
        self,
        backup_service: EncryptedOffsiteBackupService,
        *,
        backup_directories: dict[str, str | Path],
        restore_drill_enabled: bool = False,
    ) -> None:
        if not callable(getattr(backup_service, "backup_file", None)) or not callable(
            getattr(backup_service, "restore_to_staging", None)
        ):
            raise ValueError("encrypted backup service is incomplete")
        if not isinstance(backup_directories, dict) or not backup_directories:
            raise ValueError("backup directory mapping is required")
        self.backup_service = backup_service
        self.backup_directories = {
            name: Path(directory).expanduser().resolve()
            for name, directory in backup_directories.items()
        }
        if any(not isinstance(name, str) or not name for name in self.backup_directories):
            raise ValueError("backup component names must be non-empty strings")
        if not isinstance(restore_drill_enabled, bool):
            raise ValueError("restore_drill_enabled must be boolean")
        self.restore_drill_enabled = restore_drill_enabled
        self._last_restore_drill_passed = False
        self._last_restore_drill_at: str | None = None

    def readiness_report(self) -> dict[str, Any]:
        object_report_fn = getattr(self.backup_service.object_store, "readiness_report", None)
        key_report_fn = getattr(self.backup_service.key_manager, "readiness_report", None)
        object_report = object_report_fn() if callable(object_report_fn) else {}
        key_report = key_report_fn() if callable(key_report_fn) else {}
        object_healthy = object_report.get("health_check_passed") is True
        key_healthy = (
            key_report.get("health_check_passed") is True
            and key_report.get("key_rotation_verified") is True
        )
        bucket = object_report.get("bucket")
        key_id = key_report.get("key_id")
        return {
            "provider": "AWS_KMS_S3_ENCRYPTED_BACKUP",
            "health_check_passed": object_healthy and key_healthy,
            "tenant_isolation_verified": False,
            "atomicity_verified": object_report.get("atomicity_verified") is True,
            "backup_restore_verified": self._last_restore_drill_passed,
            "restore_drill_enabled": self.restore_drill_enabled,
            "restore_drill_checked_at": self._last_restore_drill_at,
            "s3_bucket": bucket,
            "kms_key_id": key_id,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "evidence_ref": f"s3://{bucket}/controlador/backups/;kms:{key_id}",
            "production_durable_claim_trusted": False,
        }

    @staticmethod
    def _identity(component: str, item: dict[str, Any], filename: str) -> tuple[str, str]:
        database_id = item.get("id") or item.get("database_id")
        stem = Path(filename).stem
        if not isinstance(database_id, str) or not database_id:
            if stem.startswith("tenant-fiscal-"):
                parts = stem.split("-")
                if len(parts) < 4:
                    raise ValueError("tenant fiscal backup filename is invalid")
                database_id = "-".join(parts[:3])
                backup_id = "-".join(parts[3:])
                return database_id, backup_id
            raise ValueError("backup result is missing database identity")
        prefix = database_id + "-"
        if not stem.startswith(prefix):
            raise ValueError("backup filename does not match its database identity")
        backup_id = stem[len(prefix):]
        if not backup_id:
            raise ValueError("backup filename is missing backup identity")
        return database_id, backup_id

    def backup(self, components: dict[str, dict[str, Any]]) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        for component_name, component in components.items():
            directory = self.backup_directories.get(component_name)
            if directory is None or not isinstance(component, dict):
                continue
            for item in component.get("results", []):
                if not isinstance(item, dict) or item.get("status") != "BACKUP_CREATED":
                    continue
                filename = item.get("filename")
                if not isinstance(filename, str) or Path(filename).name != filename:
                    results.append({"component": component_name, "status": "OFFSITE_BACKUP_FAILED",
                                    "reason": "INVALID_BACKUP_FILENAME"})
                    continue
                source = directory / filename
                try:
                    if source.is_symlink() or not source.is_file():
                        raise ValueError("local backup file is missing or unsafe")
                    database_id, backup_id = self._identity(component_name, item, filename)
                    receipt = self.backup_service.backup_file(
                        source, database_id=database_id, backup_id=backup_id
                    )
                    drill = "NOT_RUN"
                    if self.restore_drill_enabled:
                        with tempfile.TemporaryDirectory(prefix="controlador-restore-drill-") as staging:
                            artifact = self.backup_service.restore_to_staging(
                                receipt.object_key, staging_directory=staging
                            )
                            if artifact.integrity_check != "ok" or artifact.live_database_modified:
                                raise RuntimeError("offsite restore drill did not pass integrity checks")
                            artifact.path.unlink(missing_ok=True)
                        drill = "PASSED"
                    results.append({
                        "component": component_name,
                        "database_id": database_id,
                        "backup_id": backup_id,
                        "status": "OFFSITE_BACKUP_CREATED",
                        "object_key": receipt.object_key,
                        "plaintext_sha256": receipt.plaintext_sha256,
                        "plaintext_size": receipt.plaintext_size,
                        "restore_drill": drill,
                    })
                except Exception as exc:
                    results.append({
                        "component": component_name,
                        "filename": filename,
                        "status": "OFFSITE_BACKUP_FAILED",
                        "error_class": type(exc).__name__,
                    })
        created = [item for item in results if item.get("status") == "OFFSITE_BACKUP_CREATED"]
        failed = [item for item in results if item.get("status") != "OFFSITE_BACKUP_CREATED"]
        if not results:
            overall = "NO_BACKUPS_TO_REPLICATE"
        else:
            overall = "SUCCESS" if created and not failed else "PARTIAL_OR_FAILED"
        drill_passed = bool(created) and not failed and all(
            item.get("restore_drill") == "PASSED" for item in created
        )
        self._last_restore_drill_passed = drill_passed
        self._last_restore_drill_at = (
            datetime.now(timezone.utc).isoformat() if drill_passed else None
        )
        return {
            "provider": "AWS_S3_KMS_ENCRYPTED_OFFSITE",
            "status": overall,
            "results": results,
            "restore_drill_enabled": self.restore_drill_enabled,
            "restore_drill": (
                "PASSED" if created and all(item["restore_drill"] == "PASSED" for item in created)
                else "NOT_VERIFIED"
            ),
            "execution_authorized": False,
        }


def build_aws_offsite_backup_service_from_environment() -> EncryptedOffsiteBackupService:
    """Build the optional AWS KMS + S3 provider from workload identity configuration."""
    bucket = os.getenv("CONTROLADOR_BACKUP_S3_BUCKET", "").strip()
    kms_key_id = os.getenv("CONTROLADOR_BACKUP_KMS_KEY_ID", "").strip()
    region = os.getenv("CONTROLADOR_AWS_REGION", "").strip() or None
    retention_raw = os.getenv("CONTROLADOR_BACKUP_OBJECT_LOCK_RETENTION_DAYS", "").strip()
    if not bucket or not kms_key_id or not retention_raw:
        raise RuntimeError(
            "AWS offsite backup requires S3 bucket, KMS key ID and Object Lock retention configuration"
        )
    try:
        retention_days = int(retention_raw)
    except ValueError as exc:
        raise RuntimeError("Object Lock retention days must be an integer") from exc
    kms = AwsKmsBackupKeyManager(kms_key_id, region_name=region)
    object_store = AwsS3BackupObjectStore(
        bucket,
        kms_key_id=kms_key_id,
        retention_days=retention_days,
        region_name=region,
    )
    return EncryptedOffsiteBackupService(object_store, kms)



def build_aws_postgres_offsite_backup_service_from_environment():
    """Build PostgreSQL-specific AES-GCM + KMS + immutable S3 transport."""
    from core.encrypted_postgres_offsite_backup import EncryptedPostgresOffsiteBackupService

    bucket = os.getenv("CONTROLADOR_BACKUP_S3_BUCKET", "").strip()
    kms_key_id = os.getenv("CONTROLADOR_BACKUP_KMS_KEY_ID", "").strip()
    region = os.getenv("CONTROLADOR_AWS_REGION", "").strip() or None
    retention_raw = os.getenv("CONTROLADOR_BACKUP_OBJECT_LOCK_RETENTION_DAYS", "").strip()
    if not bucket or not kms_key_id or not retention_raw:
        raise RuntimeError(
            "PostgreSQL offsite backup requires S3 bucket, KMS key ID and Object Lock retention"
        )
    try:
        retention_days = int(retention_raw)
    except ValueError as exc:
        raise RuntimeError("Object Lock retention days must be an integer") from exc
    kms = AwsKmsBackupKeyManager(
        kms_key_id,
        region_name=region,
        encryption_context={
            "application": "Controlador-trade",
            "purpose": "offsite-backup-data-key",
            "format": "controlador-encrypted-postgresql-backup-v1",
        },
    )
    object_store = AwsS3BackupObjectStore(
        bucket, kms_key_id=kms_key_id, retention_days=retention_days, region_name=region
    )
    return EncryptedPostgresOffsiteBackupService(object_store, kms)
